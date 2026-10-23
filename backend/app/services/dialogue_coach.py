"""Generate a short teaching response from the student's actual words."""
from __future__ import annotations

import asyncio
import logging
import re
import time
from typing import Literal

from openai import AsyncOpenAI
from pydantic import BaseModel, Field

from backend.app.models import SystemConfigIn
from backend.app.services.assessment import explicitly_unknown
from backend.app.services.assessment import render_choice
from backend.app.services.prompt_templates import TRUST_BOUNDARY, build_coaching_prompt

logger = logging.getLogger("uvicorn.error.coach")


class CoachingReply(BaseModel):
    feedback: str = Field(min_length=3, max_length=180)
    question: str = Field(default="", max_length=120)
    understanding: Literal["clear", "partial", "unclear"]
    support: Literal["none", "hint", "explanation"]
    source: Literal["model", "fallback"] = "model"


class DialogueCoach:
    def __init__(self, config: SystemConfigIn):
        self.model = config.dashscope_code_model
        self.client = AsyncOpenAI(api_key=config.dashscope_api_key, base_url=config.dashscope_base_url,
                                  timeout=7, max_retries=0)

    async def respond(self, *, question: dict, history: list[dict], evidence: str,
                      interactions: int, must_advance: bool) -> CoachingReply:
        started = time.monotonic()
        options = {"response_format": {"type": "json_object"}}
        if self.model.startswith(("qwen3.5", "qwen3.6", "qwen3.7", "qwen3.8")):
            options["extra_body"] = {"enable_thinking": False}
        try:
            response = await asyncio.wait_for(self.client.chat.completions.create(
                model=self.model, max_tokens=400, temperature=.5,
                messages=[{"role": "system", "content": TRUST_BOUNDARY + "\n" + build_coaching_prompt(
                    question=question, evidence=evidence, interactions=interactions, must_advance=must_advance)},
                    *history[-8:]], **options), timeout=8)
            reply = CoachingReply.model_validate_json(response.choices[0].message.content or "")
            if re.search(r"```|[├└│]|\\[nrt]", reply.feedback + reply.question):
                raise ValueError("互动文字包含不适合语音朗读的代码或图示")
            if question.get("interview_focus"):
                from backend.app.services.report_interview import MINUTIAE
                if MINUTIAE.search(reply.question):
                    raise ValueError("互动偏向过细实现")
                if re.search(r"\b\w*(?:ExprAST|StmtAST|ASTNode|NewTemp|EnterScope)\w*\b", reply.question):
                    raise ValueError("互动退回具体类型或接口考查")
                if question["interview_focus"] == "ai_reflection" and re.search(
                        r"\$[a-z]\d|寄存器编号|指令编码|请解释.{0,10}算法|如何构造|当.{0,10}寄存器|哪个变量.{0,8}(?:换出|溢出)|分配策略.{0,8}边界", reply.question, re.I):
                    raise ValueError("AI反思偏离分工和验证")
            if re.fullmatch(r"(?:好的|很好|不错|明白了|明白|嗯|对|正确)[。！!，,\s]*", reply.feedback):
                raise ValueError("反馈未回应学生的具体理解")
            if not must_advance and not reply.question.strip():
                raise ValueError("缺少互动问题")
            logger.info("Dynamic coaching elapsed_s=%.2f interactions=%s", time.monotonic() - started, interactions)
            return reply
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Dynamic coaching unavailable (%s), using a bounded teaching cue", type(exc).__name__)
            return self.fallback(question, history, interactions, must_advance)

    @staticmethod
    def fallback(question: dict, history: list[dict], interactions: int, must_advance: bool) -> CoachingReply:
        answer = next((item["content"] for item in reversed(history) if item["role"] == "user"), "")
        if must_advance:
            return CoachingReply(feedback="这部分可以回到你报告中的设计，用一个小样例核对说明与实际行为是否一致。",
                                 question="", understanding="partial", support="hint", source="fallback")
        cues = question.get("guidance_choices") or []
        cue = cues[min(interactions, len(cues) - 1)] if cues else None
        needs_help = explicitly_unknown(answer) or bool(re.search(r"不太?(?:清楚|明白|理解)|(?:举|给).{0,6}例子|听不懂|想不起来", answer))
        if needs_help:
            feedback = "没关系，我们先把问题拆小一点，一起找线索。"
        else:
            quoted = re.sub(r"[\s。！？]", "", answer)[:16]
            feedback = f"你提到“{quoted}”，我们顺着这点再想一小步。"
        context = question.get("report_context") or {}
        if question.get("interview_focus") == "ai_reflection":
            prompt = ["这部分哪些判断是你亲自作出的，哪些还需要自己检查？",
                      "如果AI的建议有错，你准备拿什么小样例去发现？",
                      "验证以后，你会怎样区分已经确认和还没确认的内容？"][min(interactions, 2)]
        elif needs_help and cue:
            prompt = render_choice(cue)
        elif context:
            prompt = (f"回到你报告中的{context['task_title']}，你能用自己的一个例子说明刚才的想法吗？"
                      if interactions == 0 else "如果按你刚说的办法处理，哪一种输入最值得再检查一下？")
        else:
            prompt = cue["question"] if cue else "你能举一个简单输入，说说你希望这一步输出什么吗？"
        return CoachingReply(feedback=feedback, question=prompt, understanding="unclear" if needs_help else "partial", support="hint", source="fallback")

    async def close(self) -> None:
        await self.client.close()
