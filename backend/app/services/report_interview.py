"""Build an evidence-bound defense of this submission, then cache its wording."""
from __future__ import annotations

from copy import deepcopy
import hashlib
import json
import logging
import re
import time

PLAN_VERSION = 11
REPORT_FOCUSES = ("design", "gap", "improvement", "theory")
LEGACY_MAIN_FOCUSES = ("design", "gap")
REFLECTION_QUESTIONS = (
    "做这份作业时，你可能参考过AI、课件或别人的写法。你凭什么判断一条建议可以用？",
    "不管有没有用过AI，最后都要自己核对作业结果。你亲自做过哪项检查，让你对结果更有把握？",
    "假设AI给出的做法跟你预想的不一样。换到这份作业上，你会先检查哪一点再决定要不要采纳？",
    "做这份作业时，有些思路可以参考AI或资料，有些决定得自己拿主意。哪一处决定最能体现你自己的判断？",
    "如果AI或参考资料给的办法能跑通，但你还没弄懂原因。你会怎么确认自己真正理解了这一步？",
)
LABELS = dict(strength="报告亮点与依据", design="报告亮点、设计与取舍", gap="不足与待核实之处",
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


def interview_stages(analysis: dict) -> list[tuple[dict, list[dict]]]:
    # Review every stage, but defend only the confirmed continuous progress.
    # Below milestone one, discuss the existing first-stage work only.
    limit = max(1, int(analysis.get("stage_progress", {}).get("stage_index", 0)))
    return [(s, tasks) for s in analysis.get("stage_assessments", [])[:limit]
            if (tasks := [t for t in s["tasks"] if discussable(analysis, t)])]


def attach_reflection(plan: list[dict]) -> list[dict]:
    for q in plan:
        if q.get("stage_id") in {"phase3", "phase4"} and q.get("interview_focus") == "gap":
            q["focus"] = "不足、验证与改进"
            q["report_context"]["verification_goal"] = q["focus"]
    if plan and plan[-1].get("report_context"):
        plan[-1]["reflection_follow_up"] = REFLECTION_QUESTIONS[0]
    return plan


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
            "区分报告声称、源码证据和实际运行；不以背概念、报工具名或仅选对选项代替作业熟悉度"] +
            (["结合自己的设计说明想解决的问题、优势与取舍；亮点并入本题交流，不另开主问题"] if focus == "design" else []))


def build_report_plan(analysis: dict, *, plan_version: int = PLAN_VERSION) -> list[dict]:
    from backend.app.services.assessment import Question, render_choice
    from backend.app.services.method_questions import method_candidate
    plan = []
    stages = interview_stages(analysis)
    focuses = ("design",) if plan_version >= 11 else LEGACY_MAIN_FOCUSES
    for stage_index, (stage, tasks) in enumerate(stages):
        # Classroom knowledge is drawn separately for each round.
        # Stable IDs keep the meaning of retained historical questions.
        for order, focus in enumerate(focuses):
            index = REPORT_FOCUSES.index(focus) + 1
            task = tasks[order % len(tasks)]
            context = context_for(analysis, task, focus)
            plan.append(Question(id=f"report_{stage['stage_id']}_{index + 1}", stage_id=stage["stage_id"],
                stage_name=stage["stage_name"], category="theory" if focus == "theory" else "implementation",
                **method_candidate(context, focus, choice=(stage_index + order) % 2 == 1, seed=index)).model_dump())
    if not stages:
        plan.append(Question(id="impl_scope", focus="当前材料与完成范围", category="implementation",
            question="你提交的材料里，哪一部分最能说明你已经完成的工作？").model_dump())
    for question in plan:
        question["follow_up_when_insufficient"] = [render_choice(c) for c in question["guidance_choices"]]
    return attach_reflection(plan)


def plan_fingerprint(plan: list[dict]) -> str:
    return hashlib.sha256(json.dumps([{k: q.get(k) for k in
        ["id", "report_context", "interview_focus", "question_type", "choice_evaluation", "reflection_follow_up", "learning_goal"]}
        for q in plan], ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def reduce_saved_report_plan(analysis: dict) -> list[dict] | None:
    """Retain the design question and verified context from each covered stage."""
    from backend.app.services.assessment import Question
    plan = analysis.get("question_plan", [])
    if len({q.get("id") for q in plan}) != len(plan):
        return None
    stages = {s["stage_id"] for s, tasks in interview_stages(analysis)}
    if not stages:
        return deepcopy(plan) if len(plan) == 1 and plan[0].get("id") == "impl_scope" else None
    version = analysis.get("interview_policy", {}).get("plan_version")
    old_focuses = ["strength", *REPORT_FOCUSES] if version == 6 else list(REPORT_FOCUSES)
    for sid in stages:
        topics = [q.get("interview_focus") for q in plan
                  if q.get("stage_id") == sid and q.get("interview_focus") != "ai_reflection"]
        expected = old_focuses
        if version in {9, 10}:
            expected = list(LEGACY_MAIN_FOCUSES)
            if version == 9 and sid in {"phase1", "phase2"}:
                expected.append("theory")
        if sorted(topics, key=str) != sorted(expected):
            return None
    kept = deepcopy([q for q in plan if q.get("stage_id") in stages and q.get("interview_focus") == "design"])
    for q in kept:
        if q.get("interview_focus") == "design":
            q["focus"] = LABELS["design"]
            q.setdefault("report_context", {})["verification_goal"] = LABELS["design"]
            q["sufficient_answer_criteria"] = list(dict.fromkeys(q.get("sufficient_answer_criteria", []) +
                ["结合自己的设计说明想解决的问题、优势与取舍；亮点并入本题交流，不另开主问题"]))
        Question.model_validate(q)
    return attach_reflection(kept)


def simplify_saved_plan(analysis: dict) -> list[dict]:
    """New wording from saved evidence; retain human-verified task context."""
    from backend.app.services.method_questions import method_candidate
    from backend.app.services.assessment import Question, render_choice
    plan = build_report_plan(analysis)
    for q in plan:
        candidates = [old for old in analysis.get("question_plan", [])
            if old.get("task_id") == q.get("task_id") and old.get("report_context")]
        candidates.sort(key=lambda old: (old.get("interview_focus") != q.get("interview_focus"), old.get("interview_focus") != "design"))
        previous = candidates[0]["report_context"] if candidates else None
        if not previous or not q.get("report_context"):
            continue
        for key in ("implementation_details", "report_summary", "source_refs", "strengths", "weaknesses", "tests",
                    "task_status", "evidence_basis", "caution"):
            if key in previous:
                q["report_context"][key] = deepcopy(previous[key])
        candidate = method_candidate(q["report_context"], q["interview_focus"], choice=q["question_type"] == "choice", seed=0)
        q.update(Question.model_validate(dict(q, **candidate)).model_dump())
        q["follow_up_when_insufficient"] = [render_choice(c) for c in q["guidance_choices"]]
    return attach_reflection(plan)


def refine_report_plan(analysis: dict, config) -> dict:
    """One cached wording pass over saved evidence; never rereads student files."""
    if analysis.get("interview_policy", {}).get("plan_version", 0) < 6:
        return analysis
    from backend.app.services.method_questions import contextualize_method_question, refresh_saved_guidance
    analysis = refresh_saved_guidance(analysis)
    plan = analysis.get("question_plan", [])
    fingerprint = plan_fingerprint(plan)
    version = analysis.get("interview_policy", {}).get("plan_version", PLAN_VERSION)
    previous = analysis.get("_interview_plan_generation", {})
    if previous.get("version") == version and previous.get("source_fingerprint") == fingerprint and previous.get("status") in {"model", "model_with_fallback", "fallback", "reused", "simplified"}:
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
        editable = [q for q in plan if q.get("interview_focus") in {"strength", "design", "gap", "improvement", "theory"}]
        for q in editable:
            context = q.get("report_context", {})
            tid = context.get("task_id", q.get("task_id", ""))
            if tid and tid not in facts:
                facts[tid] = {k: context.get(k) for k in ["task_title", "task_status", "evidence_basis"]}
                for key in ("strengths", "weaknesses"):
                    facts[tid][key] = context.get(key, [])[:1]
                facts[tid]["design_summary"] = context.get("report_summary", context.get("implementation_details", ""))[:200]
            slots.append({k: q.get(k) for k in ["id", "stage_name", "question_type", "choice_evaluation", "interview_focus", "learning_goal", "question", "options", "correct_option"]} | {"task_id": tid})
        prompt = """你负责为保存的学生报告生成具体、口语化的主问题。facts按任务去重，questions指定不可改变的ID、题型和主题。
主线是帮助学生弄清自己的方法、发现知识薄弱点并补足。design问采用什么办法或为什么这样做，gap从报告疑点提出一个容易理解的小情境，theory只问一个能帮助理解该方法的基本道理。
用平时聊天的话。先用一句话交代学生正在讨论哪一步或遇到什么情况，再问一个具体问题，通常两句话约35至85字。背景能帮学生听懂问题，但不先给答案，不照念报告审查摘录。解释必要术语，避免含糊的“这一步”“它”“图个啥”，不同时问方法、原理、优点、测试等多件事。
questions已提供基础问法，这是难度上限：沿用其意思，只用该学生报告的一点做法使说法更贴近本人；不能因为facts有高级实现就升级难度。事实太复杂时直接保留基础问法，不必改写。
把高级术语翻成白话：变量信息像登记本，程序结构像一棵树，中间形式像过渡记录，最后结果像能执行的步骤。不要问哈希和链表选择、作用域机制、三地址码、汇编、字节地址、工具规则或缺失功能如何补上，不默认学生应掌握这些细节。找知识薄弱点不等于让学生承诺补代码。
从对应task_id的事实取材：如报告区分关键字与变量名，可问“这样做想避免什么混淆？”；如先生成中间代码再生成目标代码，可问“为什么分两步？”。这些仅是问法示例，不可冒充学生报告事实。
少问或不问代码：不考算法步骤、结构体、字段、指针、函数名、文件名、行号、工具语法或寄存器细节；后续追问也不转入这些细节。必要的课程概念换成白话说明。报告声明不能说已运行成功；审查发现不能冒充报告原文。
无明确亮点时问设计意图，无缺陷证据时请其自查边界和验证；不虚构bug、缺少文件、性能问题或新增功能要求。
choice题问句只描述情境，不把选项再重复放进问句。两个选项单独放options，每项约8至18字；不能用“认真做/什么都不做”作空泛选项。reasoning无唯一答案，correct_option=null；knowledge才填合法字母，正确项须符合基本道理。
open题options=[]、correct_option=null。仅输出指定ID，不增删合并、不改主题或范围；AI反思延伸由程序保留，不在本次生成。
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
                if not isinstance(entry.get("question"), str) or not 8 <= len(entry["question"]) <= 100:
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
                from backend.app.services.method_questions import CODE_DETAIL, TECHNICAL_QUESTION
                from backend.app.services.spoken_turns import one_question
                stem = item["question"].replace("?", "？").strip()
                wording = stem + "".join(item["options"])
                if CODE_DETAIL.search(wording) or TECHNICAL_QUESTION.search(wording) or one_question(stem) != stem or any(len(o) > 30 for o in item["options"]):
                    raise ValueError("planner wording is not plain and focused")
                if not original["report_context"].get("weaknesses") and re.search(
                        r"缺少|缺乏|但缺|样例较少|没有.{0,5}(?:源码|测试|输出)", item["question"]):
                    raise ValueError("planner invents a missing artifact")
                item["question"] = contextualize_method_question(item["task_id"], item["interview_focus"], stem)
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
    result["_interview_plan_generation"] = dict(version=version, status=status, model=config.dashscope_code_model,
        source_fingerprint=fingerprint, elapsed_seconds=round(time.monotonic() - started, 2), reason=reason,
        rejected_question_ids=rejected)
    return result
