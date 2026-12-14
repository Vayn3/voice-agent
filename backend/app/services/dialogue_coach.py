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
from backend.app.services.spoken_turns import feedback_statements, one_question, EXAMPLE_REQUEST

logger = logging.getLogger("uvicorn.error.coach")


class CoachingReply(BaseModel):
    feedback: str = Field(default="", max_length=180)
    question: str = Field(default="", max_length=120)
    understanding: Literal["clear", "partial", "unclear"]
    support: Literal["none", "hint", "explanation"]
    source: Literal["model", "fallback"] = "model"
    fallback_reason: str = ""


class DialogueCoach:
    def __init__(self, config: SystemConfigIn):
        self.model = config.dashscope_code_model
        self.client = AsyncOpenAI(api_key=config.dashscope_api_key, base_url=config.dashscope_base_url,
                                  timeout=7, max_retries=0)
        self.recent_teacher_turns: list[str] = []

    def remember_teacher_turn(self, text: str) -> None:
        if text.strip():
            self.recent_teacher_turns = [*self.recent_teacher_turns[-3:], text[:300]]

    async def respond(self, *, question: dict, history: list[dict], evidence: str,
                      interactions: int, must_advance: bool) -> CoachingReply:
        started = time.monotonic()
        options = {"response_format": {"type": "json_object"}}
        if self.model.startswith(("qwen3.5", "qwen3.6", "qwen3.7", "qwen3.8")):
            options["extra_body"] = {"enable_thinking": False}
        validation_step = "model_request"
        try:
            response = await asyncio.wait_for(self.client.chat.completions.create(
                model=self.model, max_tokens=400, temperature=.7,
                messages=[{"role": "system", "content": TRUST_BOUNDARY + "\n" + build_coaching_prompt(
                    question=question, evidence=evidence, interactions=interactions, must_advance=must_advance,
                    recent_teacher_turns=self.recent_teacher_turns)},
                    *history[-8:]], **options), timeout=8)
            validation_step = "reply_schema"
            reply = CoachingReply.model_validate_json(response.choices[0].message.content or "")
            answer = next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
            short_choice = question.get("question_type") == "choice" and len(answer.strip()) < 12
            if must_advance or question.get("learning_goal") and reply.understanding == "clear" and not explicitly_unknown(answer) and not short_choice:
                # The controller won't speak this optional question. Rejecting
                # it would turn a clear answer into a fallback and force more
                # questions merely because unused model output was verbose.
                reply.question = ""
            validation_step = "spoken_format"
            if re.search(r"```|[├└│]|\\[nrt]", reply.feedback + reply.question):
                raise ValueError("互动文字包含不适合语音朗读的代码或图示")
            if question.get("learning_goal"):
                from backend.app.services.method_questions import CODE_DETAIL
                if CODE_DETAIL.search(reply.feedback + reply.question):
                    raise ValueError("互动转向代码细节")
            # Models occasionally put a second question inside feedback. Remove
            # it before a caller can append a main question or AI reflection.
            reply.feedback = feedback_statements(reply.feedback)
            reply.question = "" if must_advance else one_question(reply.question)
            if EXAMPLE_REQUEST.search(reply.question):
                cue = self.fallback(question, history, interactions, must_advance)
                reply.question = cue.question
                reply.support = cue.support
                reply.source = "fallback"
                reply.fallback_reason = "generic_example_question"
            validation_step = "topic_scope"
            if question.get("interview_focus"):
                from backend.app.services.report_interview import MINUTIAE
                if MINUTIAE.search(reply.question):
                    raise ValueError("互动偏向过细实现")
                if re.search(r"\b\w*(?:ExprAST|StmtAST|ASTNode|NewTemp|EnterScope)\w*\b", reply.question):
                    raise ValueError("互动退回具体类型或接口考查")
                if question["interview_focus"] == "ai_reflection" and re.search(
                        r"\$[a-z]\d|寄存器编号|指令编码|请解释.{0,10}算法|如何构造|当.{0,10}寄存器|哪个变量.{0,8}(?:换出|溢出)|分配策略.{0,8}边界", reply.question, re.I):
                    raise ValueError("AI反思偏离分工和验证")
            if question.get("learning_goal"):
                from backend.app.services.method_questions import CODE_DETAIL, TECHNICAL_QUESTION
                introduced = question.get("question", "") + next((m["content"] for m in reversed(history) if m["role"] == "user"), "")
                new_detail = any(m.group() not in introduced for m in TECHNICAL_QUESTION.finditer(reply.question))
                if CODE_DETAIL.search(reply.feedback + reply.question) or new_detail:
                    raise ValueError("互动没有保持通俗且只问一点")
            validation_step = "understanding"
            if re.fullmatch(r"(?:好的|很好|不错|明白了|明白|嗯|对|正确)[。！!，,\s]*", reply.feedback):
                raise ValueError("反馈未回应学生的具体理解")
            if question.get("learning_goal") and reply.understanding == "clear" and history and explicitly_unknown(history[-1].get("content", "")):
                raise ValueError("不能把明确不会判为已经理解")
            if not must_advance and not reply.question.strip() and not (question.get("learning_goal") and reply.understanding == "clear"):
                raise ValueError("缺少互动问题")
            logger.info("Dynamic coaching elapsed_s=%.2f interactions=%s", time.monotonic() - started, interactions)
            return reply
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("Dynamic coaching unavailable (%s, %s), using a topic-specific cue", type(exc).__name__, validation_step)
            reply = self.fallback(question, history, interactions, must_advance)
            reply.fallback_reason = validation_step
            return reply

    @staticmethod
    def fallback(question: dict, history: list[dict], interactions: int, must_advance: bool) -> CoachingReply:
        answer = next((item["content"] for item in reversed(history) if item["role"] == "user"), "")
        from backend.app.services.method_questions import BANK, DEFAULT
        concept = BANK.get(question.get("task_id"), DEFAULT)[2]
        goal = question.get("learning_goal") or concept
        if must_advance:
            return CoachingReply(feedback=feedback_statements(goal), question="", understanding="partial",
                support="explanation", source="fallback")
        cues = question.get("guidance_choices") or []
        cue = cues[min(interactions, len(cues) - 1)] if cues else None
        needs_help = explicitly_unknown(answer) or bool(re.search(r"不太?(?:清楚|明白|理解)|(?:举|给).{0,6}例子|听不懂|想不起来", answer))
        if needs_help:
            feedback = "没关系。" if interactions == 0 else ""
        else:
            feedback = ""
        if question.get("task_id") == "p1-lexer" and re.search(r"计算|算出|执行|运行", answer):
            feedback = "计算结果是后面的工作，这里先要认出一个个词。"
        clarification = question.get("task_id") == "p1-parser" and bool(re.search(r"(?:少|缺).{0,5}括号.{0,18}(?:指|哪|什么)|(?:指|哪).{0,12}(?:少|缺).{0,4}括号", answer))
        if question.get("classroom_context"):
            if interactions == 0:
                prompt = question["classroom_context"]["hint"]
            else:
                feedback = question["classroom_context"]["reference_answer"]
                prompt = "这里哪一处你还拿不准？"
        elif question.get("interview_focus") == "ai_reflection":
            prompt = ["这部分哪些判断是你亲自作出的？", "你凭什么决定采纳那条建议？",
                      "哪些结论是你自己确认过的？"][min(interactions, 2)]
        elif clarification:
            feedback = "这里指程序里的左右括号没有配成一对。"
            prompt = "你希望出错提示指向哪里？"
        elif needs_help and cue:
            prompt = render_choice(cue)
        else:
            prompts = {
                "p1-lexer": ("你当时是按字符特点来分，还是按词的内容来分？", "认出词以后，下一步要用到什么信息？"),
                "p1-parser": ("你靠什么判断这些词能组成一句合法的话？", "什么样的写法会被你判为不符合规则？"),
                "p1-ast": ("树里的上下层表示什么关系？", "它怎样帮你看清先处理哪一部分？"),
                "p1-language": ("你最先确定的是哪一种写法规则？", "哪些写法是你明确不支持的？"),
                "p2-symbols": ("再次遇到同一个变量时，怎样找到先前记的信息？", "修改它的值时，哪项原有信息需要保留？"),
                "p2-semantics": ("你怎么区分写法有错和用法不合理？", "变量没有定义时，你的程序会怎么提醒？"),
                "p2-interpreter": ("这一步要用到前面处理得到的什么信息？", "你按什么决定两步计算的先后顺序？"),
                "p2-error-coverage": ("哪类错误是你最先考虑的？", "这些错误处理里，哪一步你还没想清楚？"),
                "p3-ir": ("这份中间结果替后面的处理省掉了什么工作？", "换一种最终运行方式，哪些前面的工作可以保留？"),
                "p4-registers": ("后面还要用到的结果，怎样避免被提前覆盖？", "结果用完以后，它占的位置可以怎样处理？"),
                "p4-target": ("最后生成的内容与原程序要保持什么一致？", "输出和预期不一致时，你先核对哪一步？"),
            }.get(question.get("task_id"), ("你作这个选择时，主要考虑了什么？", "这一步你还拿不准的是哪一点？"))
            prompt = prompts[min(interactions, 1)]
        explanation = bool(question.get("classroom_context") and interactions > 0 or clarification)
        return CoachingReply(feedback=feedback_statements(feedback), question=one_question(prompt),
            understanding="unclear" if needs_help else "partial", support="explanation" if explanation else "hint", source="fallback")

    async def close(self) -> None:
        await self.client.close()
