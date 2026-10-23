"""Build an evidence-bound defense of this submission, then cache its wording."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
import re
import time

LABELS = dict(strength="报告亮点与依据", design="自己的设计与取舍", gap="不足与待核实之处",
              improvement="改进思路与反思", theory="与本设计有关的基本原理", ai_reflection="AI辅助与独立判断")
REPORT_WORDS = r"报告(?:中|描述|声称|提及|提到|定义|提供|列出|详细)|文档(?:中|描述|章节|第)|设计说明"
MINUTIAE = re.compile(r"%left|%right|负向断言|复制.{0,6}(?:line|column|行列)|yylval|yylineno|元数据|性能|复杂度|调用约定|NewTemp|EnterScope|offset|beq|回填地址|目标标号|哪一行|行号列号|短路求值|指令序列|最近最久|首选将哪个|增加一个.{0,8}类型|主要靠什么保证|嵌套.{0,8}(?:注释|/|星号)", re.I)


def findings_for(analysis: dict, task: dict) -> list[dict]:
    return [dict(f, source_file=review.get("file", "")) for review in analysis.get("file_reviews", [])
            for f in review.get("findings", []) if f.get("task_id") == task["task_id"]]


def discussable(analysis: dict, task: dict) -> bool:
    if task.get("optional") or not any(str(e).strip() for e in task.get("evidence", [])):
        return False
    if task["status"] in {"met", "partial"} and task["score"] > 0:
        return True
    # A reported design can be defended without pretending its code was verified.
    return task["status"] == "insufficient_evidence" and bool(re.search(
        REPORT_WORDS, task.get("implementation_details", "")))


def _unique(values: list, limit: int = 3) -> list[str]:
    return list(dict.fromkeys(str(v).strip()[:180] for v in values if str(v).strip()))[:limit]


def context_for(analysis: dict, task: dict, focus: str) -> dict:
    findings = findings_for(analysis, task)
    strengths = _unique(task.get("strengths", []) + [s for f in findings for s in f.get("strengths", [])])
    weaknesses = _unique(task.get("weaknesses", []) + [s for f in findings for s in f.get("weaknesses", [])])
    tests = _unique([s for f in findings for s in f.get("tests", [])])
    descriptions = _unique([f.get("implementation_details", "") for f in findings], 2)
    description = ("；".join(descriptions) or task.get("implementation_details", ""))[:1100]
    refs = _unique(task.get("evidence", []) + [r for f in findings for r in f.get("evidence", [])], 5)
    reported = bool(re.search(REPORT_WORDS, task.get("implementation_details", "")))
    observation = ((strengths[0] if strengths else description) if focus == "strength" else
                   (weaknesses[0] if weaknesses else "当前审查未指出明确缺陷，仍可核对边界和验证充分性")
                   if focus in {"gap", "improvement"} else description)
    return dict(task_id=task["task_id"], task_title=task.get("title", task["task_id"]),
                source_refs=refs, task_status=task["status"],
                evidence_basis="reported_design" if reported else "reviewed_material",
                observation=observation[:300], implementation_details=description,
                report_summary=task.get("implementation_details", "")[:650],
                observation_source="review_finding" if focus in {"gap", "improvement"} else "report_or_source",
                strengths=strengths, weaknesses=weaknesses, tests=tests,
                verification_goal=LABELS[focus],
                caution="仅有报告描述不等于实现或运行已验证；材料缺失不等于学生不熟悉，不预判缺陷或代写。")


def _candidate(context: dict, focus: str, *, choice: bool, seed: int) -> dict:
    from backend.app.services.compiler_questions import make_choices, question_pool
    title = context["task_title"]
    observation = context.get("report_summary", context["observation"]) if focus == "design" else context["observation"]
    excerpt = re.split(r"[。；\n]", observation)[0][:60]
    lead = (f"审查中，{title}还有一处待核实：“{excerpt}”。" if focus in {"gap", "improvement"}
            else f"你提交的{title}材料写到“{excerpt}”。")
    prompts = dict(strength="你觉得这一点解决了什么问题，能用自己的例子说明吗？",
        design="你当时为什么选择这种处理思路？",
        gap="针对这一处待核实的内容，你会先用什么小例子检查？",
        improvement="如果再完善这部分，你最想先改什么，为什么？")
    cues = {
        "strength": [(f"要说明{title}中这处设计的好处，哪种方式更有说服力？", "用自己的小样例说明设计带来的效果", "只重复设计名称，不核对行为"),
                     ("如果换一组输入，你会怎样核对这个好处？", "比较处理前后的预期变化", "默认所有输入都有相同结果")],
        "design": [(f"解释你在{title}中的设计，哪种方式更清楚？", "沿一个输入说明各步如何衔接及取舍", "只报工具和模块名称"),
                   ("比较两种设计时，先考虑什么？", "自己要解决的问题和各自的限制", "哪种写法听起来更复杂")],
        "gap": [(f"核实你材料中的这处{title}问题，先做哪件事？", "准备能触发该情况的小输入并核对结果", "避开待核实情况，只展示正常样例"),
                ("暂时缺少运行证据时，应怎样描述结论？", "明确说尚未验证并说明要补的证据", "直接认定程序正确或学生不会")],
        "improvement": [(f"改进这处{title}设计后，怎样确认没有引入新问题？", "同时检查原有正确样例和问题样例", "只改报告说明，不核对处理结果"),
                        ("如果只能先做一项改进，应怎样选择？", "说明最影响当前行为的问题及验证方法", "只按改动看起来是否复杂选择")],
    }
    if focus == "theory":
        pool = question_pool(dict(task_id=context["task_id"], title=title, evidence=context["source_refs"]))
        base = pool[0]
        choices = base["guidance_choices"]
        question = f"结合你报告中的{title}，{base['question']}"
    else:
        choices = make_choices(cues[focus], seed)
        question = lead + prompts[focus]
    if choice:
        question = (f"结合你报告中的{title}，" if focus == "theory" else lead) + choices[0]["question"]
    if focus == "improvement" and not context["weaknesses"]:
        question = (f"回看你报告里的{title}，" + choices[0]["question"] if choice else
                    f"回看你报告里的{title}，如果再做一次，你最想补哪一个验证例子，为什么？")
    return dict(task_id=context["task_id"], focus=LABELS[focus], interview_focus=focus,
        question=question, question_type="choice" if choice else "open",
        options=choices[0]["options"] if choice else [],
        choice_evaluation="knowledge" if focus == "theory" else "reasoning",
        correct_option=choices[0]["correct_option"] if choice and focus == "theory" else None,
        guidance_choices=choices, report_context=context, evidence_hint="；".join(context["source_refs"]),
        sufficient_answer_criteria=["联系自己报告中的设计、样例或验证经历解释理由，允许指出尚未实现或尚未验证",
            "区分报告声称、源码证据和实际运行；不以背概念、报工具名或仅选对选项代替作业熟悉度"])


def build_report_plan(analysis: dict) -> list[dict]:
    from backend.app.services.assessment import Question, render_choice
    from backend.app.services.compiler_questions import ai_question, main_question
    plan = []
    stages = [(s, [t for t in s["tasks"] if discussable(analysis, t)]) for s in analysis["stage_assessments"]]
    stages = [(s, tasks) for s, tasks in stages if tasks]
    for stage_index, (stage, tasks) in enumerate(stages):
        # Four report topics and one related concept. Rotate tasks to avoid
        # repeatedly examining one easy or unverifiable aspect of a whole stage.
        for index, focus in enumerate(["strength", "design", "gap", "improvement", "theory"]):
            task = tasks[index % len(tasks)]
            context = context_for(analysis, task, focus)
            plan.append(Question(id=f"report_{stage['stage_id']}_{index + 1}", stage_id=stage["stage_id"],
                stage_name=stage["stage_name"], category="theory" if focus == "theory" else "implementation",
                **_candidate(context, focus, choice=index % 2 == (0 if stage_index % 2 == 0 or stage_index == len(stages)-1 else 1), seed=index)).model_dump())
    if stages:
        stage, tasks = stages[-1]
        context = context_for(analysis, tasks[0], "ai_reflection")
        candidate = main_question(ai_question(), choice=False)
        candidate["question"] = (f"围绕你报告里的{context['task_title']}，能说说一次你自己作决定、或检查和修改AI建议的经历吗？没用AI也可以谈独立完成的过程。")
        plan.append(Question(id="ai_reflection", stage_id=stage["stage_id"], stage_name=stage["stage_name"],
            focus=LABELS["ai_reflection"], interview_focus="ai_reflection", report_context=context,
            sufficient_answer_criteria=["说明自己与AI各自承担的工作、一次核对或修改经历，以及仍需自己判断的局限；未使用AI时谈独立验证"],
            **candidate).model_dump())
    else:
        plan.append(Question(id="impl_scope", focus="当前材料与完成范围", category="implementation",
            question="你提交的材料里，哪一部分最能说明你已经完成的工作？").model_dump())
    for question in plan:
        question["follow_up_when_insufficient"] = [render_choice(c) for c in question["guidance_choices"]]
    return plan


def refine_report_plan(analysis: dict, config) -> dict:
    """One cached wording pass over saved evidence; never rereads student files."""
    if analysis.get("interview_policy", {}).get("plan_version", 0) < 6:
        return analysis
    plan = analysis.get("question_plan", [])
    fingerprint = hashlib.sha256(json.dumps([{k: q.get(k) for k in ["id", "report_context", "interview_focus", "question_type", "choice_evaluation"]}
                                            for q in plan], ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    previous = analysis.get("_interview_plan_generation", {})
    if previous.get("version") == 6 and previous.get("source_fingerprint") == fingerprint and previous.get("status") in {"model", "model_with_fallback", "fallback"}:
        return analysis
    if not config.dashscope_api_key.strip():
        return analysis
    from openai import OpenAI
    from backend.app.services.assessment import Question
    from backend.app.services.prompt_templates import TRUST_BOUNDARY
    started = time.monotonic()
    result = deepcopy(analysis)
    rejected = []
    try:
        facts = {}
        slots = []
        editable = [q for q in plan if q.get("interview_focus") in {"strength", "design", "gap", "improvement"}]
        for q in editable:
            context = q.get("report_context", {})
            tid = context.get("task_id", q.get("task_id", ""))
            if tid and tid not in facts:
                facts[tid] = {k: context.get(k) for k in ["task_title", "task_status", "evidence_basis", "source_refs", "strengths", "weaknesses", "tests"]}
                facts[tid]["design_summary"] = context.get("report_summary", context.get("implementation_details", ""))[:500]
            slots.append({k: q.get(k) for k in ["id", "stage_name", "question_type", "choice_evaluation", "interview_focus"]} | {"task_id": tid})
        prompt = """你负责为保存的学生报告生成具体、口语化的主问题。facts按任务去重，questions指定不可改变的ID、题型和主题。
只改写四类报告题：亮点问好处凭什么成立，设计问选择与取舍，不足问待核实之处，改进问如何验证。每题一个具体点，约35至65字；不要通用题前机械加“你的报告”。
从对应task_id的事实取材：如报告区分关键字与变量名，可问“这样做想避免什么混淆？”；如先生成中间代码再生成目标代码，可问“为什么分两步？”。这些仅是问法示例，不可冒充学生报告事实。
不背算法、函数名、行号或工具语法，不考实现细枝末节；细节留给后续围绕实际回答的交流。报告声明用“报告提到”，不能说已运行成功；审查发现不能冒充报告原文。
无明确亮点时问设计意图，无缺陷证据时请其自查边界和验证；不虚构bug、缺少文件、性能问题或新增功能要求。
choice题给两个可比较的设计目的/处理/验证思路，每项12至25字；不能用“认真做/什么都不做”作空泛选项。reasoning无唯一答案，correct_option=null；knowledge才填合法字母。
open题options=[]、correct_option=null。仅输出指定ID，不增删合并、不改主题或范围；基本原理与AI题由程序保留，不在本次生成。
输出JSON：{"questions":[{"id":"原ID","question":"主问题，不含选项字母","options":[],"correct_option":null}]}。
任务事实与题目目录：""" + json.dumps(dict(facts=facts, questions=slots), ensure_ascii=False, separators=(",", ":"))
        options = dict(response_format={"type": "json_object"})
        if config.dashscope_code_model.startswith(("qwen3.5", "qwen3.6", "qwen3.7", "qwen3.8")):
            options["extra_body"] = {"enable_thinking": False}
        with OpenAI(api_key=config.dashscope_api_key, base_url=config.dashscope_base_url, timeout=45, max_retries=0) as client:
            response = client.chat.completions.create(model=config.dashscope_code_model, max_tokens=6500,
                messages=[dict(role="system", content=TRUST_BOUNDARY), dict(role="user", content=prompt)], **options)
        if response.choices[0].finish_reason == "length":
            raise ValueError("planner output truncated")
        entries = json.loads(response.choices[0].message.content)["questions"]
        by_id = {entry["id"]: entry for entry in entries}
        if len(by_id) != len(entries) or set(by_id) != {q["id"] for q in editable}:
            raise ValueError("planner IDs changed")
        rewritten = []
        for original in plan:
            if original["id"] not in by_id:
                rewritten.append(deepcopy(original))
                continue
            entry = by_id[original["id"]]
            try:
                if not isinstance(entry.get("question"), str) or not 12 <= len(entry["question"]) <= 240:
                    raise ValueError("planner question too vague or long")
                if original["question_type"] == "open" and (entry.get("options") or entry.get("correct_option")):
                    raise ValueError("planner changed open question format")
                if original.get("choice_evaluation") == "reasoning" and entry.get("correct_option") is not None:
                    raise ValueError("planner reasoning question must not have an answer key")
                item = Question.model_validate(dict(original, question=entry["question"], options=entry["options"],
                    correct_option=None if original.get("choice_evaluation") == "reasoning" else entry["correct_option"])).model_dump()
                if item["question_type"] == "choice" and len(item["options"]) != 2:
                    raise ValueError("planner choice requires two simple options")
                if MINUTIAE.search(item["question"] + "".join(item["options"])):
                    raise ValueError("planner asks implementation minutiae")
                if not original["report_context"].get("weaknesses") and re.search(
                        r"缺少|缺乏|但缺|样例较少|没有.{0,5}(?:源码|测试|输出)", item["question"]):
                    raise ValueError("planner invents a missing artifact")
            except (ValueError, TypeError, KeyError):
                item = deepcopy(original)
                rejected.append(original["id"])
            rewritten.append(item)
        result["question_plan"] = rewritten
        status, reason = "model_with_fallback" if rejected else "model", ""
    except Exception as exc:
        reason_detail = str(exc)[:100] if type(exc) is ValueError and str(exc).startswith("planner ") else type(exc).__name__
        logging.getLogger("uvicorn.error.interview").warning("Report question wording unavailable (%s); retaining evidence-bound plan", reason_detail)
        status, reason = "fallback", type(exc).__name__
    result["_interview_plan_generation"] = dict(version=6, status=status, model=config.dashscope_code_model,
        source_fingerprint=fingerprint, elapsed_seconds=round(time.monotonic() - started, 2), reason=reason,
        rejected_question_ids=rejected)
    return result
