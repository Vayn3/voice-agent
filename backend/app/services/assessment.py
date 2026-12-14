from __future__ import annotations
import re
from typing import Literal
from pydantic import BaseModel, Field, field_validator, model_validator

class TaskReview(BaseModel):
    task_id: str
    status: Literal["met", "partial", "missing", "insufficient_evidence"]
    score: float = Field(ge=0, le=100)
    implementation_details: str = Field(min_length=1)
    evidence: list[str]
    strengths: list[str]
    weaknesses: list[str]
    verification_questions: list[str]

    @field_validator("verification_questions", mode="before")
    @classmethod
    def extract_question_text(cls, value):
        # Models sometimes reuse a question_plan object in this text-only field.
        # Accept only an explicit, nonempty question string; arbitrary objects
        # must still fail validation and go through the output-repair request.
        if isinstance(value, list):
            return [item["question"].strip()
                    if isinstance(item, dict) and isinstance(item.get("question"), str) and item["question"].strip()
                    else item for item in value]
        return value

class StageReview(BaseModel):
    stage_id: str
    stage_name: str
    tasks: list[TaskReview]
    conclusion: str

class GuidanceChoice(BaseModel):
    question: str = Field(min_length=1)
    options: list[str] = Field(min_length=2, max_length=4)
    correct_option: Literal["A", "B", "C", "D"]


class Question(BaseModel):
    id: str
    task_id: str = ""
    stage_id: str = ""
    stage_name: str = ""
    category: str = "implementation"
    learning_goal: str = ""
    reflection_follow_up: str | None = None
    required: bool = True
    priority: Literal["high", "medium", "low"] = "high"
    focus: str
    question: str = Field(min_length=1)
    question_type: Literal["open", "choice"] = "open"
    choice_evaluation: Literal["knowledge", "reasoning"] = "knowledge"
    options: list[str] = Field(default_factory=list, max_length=4)
    correct_option: Literal["A", "B", "C", "D"] | None = None
    interview_focus: str = ""
    report_context: dict = Field(default_factory=dict)
    classroom_context: dict = Field(default_factory=dict)
    follow_up_when_insufficient: list[str] = Field(default_factory=list)
    guidance_choices: list[GuidanceChoice] = Field(default_factory=list, max_length=3)
    sufficient_answer_criteria: list[str] = Field(default_factory=list)
    evidence_hint: str = "未明确"

    @model_validator(mode="after")
    def validate_choice(self):
        if self.question_type == "choice" and (len(self.options) < 2 or
                self.correct_option is None and (self.choice_evaluation != "reasoning" or not self.report_context) or
                self.correct_option is not None and ord(self.correct_option) - 65 >= len(self.options)):
            raise ValueError("选择题必须有2至4个选项及范围内的正确选项")
        return self

class Analysis(BaseModel):
    report_brief: dict
    stage_assessments: list[StageReview] = Field(default_factory=list)
    question_plan: list[Question]
    teacher_attention: list[str] = Field(default_factory=list)

class ScoreComponent(BaseModel):
    score: float | None = Field(ge=0, le=100)
    rationale: str = Field(min_length=1)
    evidence: list[str] = Field(default_factory=list)
    assessment_status: Literal["assessed", "not_assessed"] = "assessed"

class Coverage(BaseModel):
    question_id: str
    answered: bool
    record_ids: list[str]

class FinalAssessment(BaseModel):
    summary: str = Field(min_length=1)
    strengths: list[str]
    weaknesses: list[str]
    improvements: list[str]
    familiarity: Literal["熟悉", "基本熟悉", "部分熟悉", "证据不足"]
    familiarity_rationale: str
    assignment: ScoreComponent
    oral_defense: ScoreComponent
    reflection: ScoreComponent
    question_coverage: list[Coverage]
    theory: ScoreComponent | None = None
    code_familiarity: ScoreComponent | None = None


def is_compiler_progress(spec: dict) -> bool:
    return spec.get("evaluation_mode") == "compiler_progress"

def selected_stages(spec: dict, stage_id: str) -> list[dict]:
    return [s for s in spec.get("stages", []) if is_compiler_progress(spec) or stage_id == "all" or s["id"] == stage_id]


def compiler_progress(reviews: list[dict], spec: dict) -> dict:
    grading = spec["grading"]
    threshold = grading["basic_threshold"]
    reached = 0
    details = []
    for index, (template, review) in enumerate(zip(spec["stages"], reviews), 1):
        tasks = {task["task_id"]: task for task in review["tasks"]}
        core = [tasks[t["id"]] for t in template["tasks"] if t.get("core")]
        basic = bool(core) and all(t["status"] in {"met", "partial"} and t["score"] >= threshold and
                                   any(e.strip() for e in t["evidence"]) for t in core)
        if basic and reached == index - 1:
            reached = index
        details.append(dict(stage_id=template["id"], basic_implemented=basic,
                            core_completion=round(sum(t["score"] for t in core) / len(core), 1) if core else 0))
    baseline = grading["anchors"][reached - 1] if reached else min(69, round(details[0]["core_completion"] / threshold * 70, 1))
    return dict(stage_index=reached, stage_id=spec["stages"][reached - 1]["id"] if reached else "",
                stage_name=spec["stages"][reached - 1]["name"] if reached else "阶段一尚未基本完成",
                baseline_score=baseline, score_ceiling=grading["ceilings"][reached], stages=details,
                note="按有证据的连续编译链路确认进度；后续未完成阶段不平均扣分。基本实现不代表全部功能已完成。")


def _one_question(text: str) -> str:
    return re.split(r"(?<=[？?])", text.strip(), maxsplit=1)[0]


def question_within_scope(text: str, implemented_ids: set[str]) -> bool:
    if re.search(r"尚未|未实现|计划|设想|打算|下一阶段|将来|未来|请补充|请新增|请扩展", text):
        return False
    modules = {"p1-parser": r"语法分析|产生式|解析表|parser\.y|Yacc|Bison|yylval", "p1-ast": r"AST|语法树",
               "p2-symbols": r"符号表", "p2-semantics": r"静态语义|语义检查|类型检查|未定义变量",
               "p3-ir": r"中间代码|(?<![a-z])IR(?![a-z])", "p4-registers": r"寄存器",
               "p4-target": r"目标指令|目标代码|MIPS"}
    return not any(task_id not in implemented_ids and re.search(pattern, text, re.IGNORECASE)
                   for task_id, pattern in modules.items())


def explicitly_unknown(answer: str) -> bool:
    text = re.sub(r"[\s，。！？,.!?]", "", answer)
    if len(text) < 40 and re.fullmatch(r"(?:你|请|能不能|可以|麻烦|先|再|能|我)*"
        r"(?:帮我选(?:一个|一下)?|帮我想(?:一下)?|给(?:我)?(?:个|一点|一些)?提示|提示一下|选哪个|怎么选|没听清|不太明白|不明白)"
        r"(?:吗|呢|吧|一下|谢谢)*", text):
        return True
    if len(text) < 35 and re.fullmatch(r"(?:我|这个|这|你|还|还是|完全|有点|不太|暂时|真的)*"
                                     r"(?:啥意思|什么意思|没听懂|没明白|听不懂|不理解|想不起来)(?:了|呢|啊|吗)*", text):
        return True
    return bool(re.fullmatch(r"(?:嗯|呃|抱歉|对不起|这个问题|这个|这部分|我|确实|还|也|暂时)*"
                             r"(?:不知道|不太了解|不了解|不太会|不会|不懂|不清楚|不记得|答不上来)"
                             r"(?:怎么做|怎么解释|怎么回答|了|呢|吧|的)*", text))


def compiler_question_plan(analysis: dict, spec: dict) -> list[dict]:
    if spec.get("interview", {}).get("plan_version", 0) >= 6:
        from backend.app.services.report_interview import build_report_plan
        return build_report_plan(analysis, plan_version=spec["interview"]["plan_version"])
    from backend.app.services.compiler_questions import BANK, ai_question, main_question, question_pool, supplementary_questions
    plan = []
    active = [stage for stage in analysis["stage_assessments"] if any(
        not task["optional"] and task["status"] in {"met", "partial"} and task["score"] > 0
        and any(e.strip() for e in task["evidence"]) for task in stage["tasks"])]
    for stage_index, stage in enumerate(active):
        implemented = [task for task in stage["tasks"] if not task["optional"]
                       and task["status"] in {"met", "partial"} and task["score"] > 0
                       and any(e.strip() for e in task["evidence"])]
        technical = [task for task in implemented if task["task_id"] in BANK] or implemented[:1]
        pools = [question_pool(task) for task in technical]
        candidates = []
        for index in range(max(len(pool) for pool in pools)):
            candidates.extend(pool[index] for pool in pools if index < len(pool))
        # A single evidenced task must still produce five distinct mains.
        candidates.extend(supplementary_questions(technical[0]))
        for index, candidate in enumerate(candidates[:5]):
            plan.append(Question(id=f"logic_{stage['stage_id']}_{index + 1}", stage_id=stage["stage_id"],
                stage_name=stage["stage_name"], category="theory" if index == 0 else "implementation",
                focus="设计作用与处理逻辑", sufficient_answer_criteria=[
                    "用自己的话说明作用、前后关系或一个简单例子；不要求背诵函数名、行号和算法细节",
                    "区分独立回答、提示后回想与仅选对选项"],
                **main_question(candidate, choice=(stage_index + index) % 2 == 0)).model_dump())
    # The sixth main in the last evidenced stage retains AI/independent verification.
    if active:
        last = active[-1]
        plan.append(Question(id="ai_reflection", stage_id=last["stage_id"], stage_name=last["stage_name"],
            focus="AI使用与独立验证", sufficient_answer_criteria=["结合实际验证经历说明自己的判断"],
            **main_question(ai_question(), choice=(len(active) - 1) % 2 == 1)).model_dump())
    else:
        plan.append(Question(id="impl_scope", category="implementation", focus="当前完成范围",
            question="你当前提交的材料主要想实现什么功能？").model_dump())
    for question in plan:
        question["follow_up_when_insufficient"] = [render_choice(cue) for cue in question["guidance_choices"]]
    return plan


def render_choice(cue: dict) -> str:
    return cue["question"] + " ".join(f"{chr(65 + index)}，{option}。" for index, option in enumerate(cue["options"]))


def render_main(question: dict) -> str:
    if question.get("question_type") == "choice":
        return render_choice(question) + ("可以选择一种思路，也可以提出自己的办法，重点说说你的理由。"
            if question.get("choice_evaluation") == "reasoning" else "你可以说选项，也可以直接说自己的想法。")
    return question["question"]


def compiler_coverage_threshold(plan: list[dict], spec: dict) -> dict:
    if spec.get("interview", {}).get("plan_version", 0) >= 10:
        count = 1 if spec["interview"]["plan_version"] >= 11 else 2
        report_plan = [q for q in plan if q.get("interview_focus") != "classroom_check"]
        return dict(required_high_priority_completed=True, max_main_questions=len(report_plan),
            main_questions_per_stage_min=count, main_questions_per_stage_max=count,
            main_questions_by_stage={sid: sum(q.get("stage_id") == sid for q in report_plan)
                for sid in dict.fromkeys(q.get("stage_id") for q in report_plan) if sid},
            classroom_questions=1, classroom_counts_as_stage_main=False,
            global_reflection_questions=0, reflection_in_follow_up=True,
            max_follow_ups_per_question=2, min_dialogue_rounds=0, follow_ups_count_as_main=False,
            done_rule=f"先随机问1道课件课堂题，再按已确认阶段各问{count}道作业主问题；课堂题独立记录，不占阶段题数。讲清楚就换题，需要时最多延伸2轮；AI反思融入末题。")
    if spec.get("interview", {}).get("plan_version", 0) >= 9:
        return dict(required_high_priority_completed=True, max_main_questions=len(plan),
            main_questions_per_stage_min=2, main_questions_per_stage_max=3,
            main_questions_by_stage={sid: sum(q.get("stage_id") == sid for q in plan)
                for sid in dict.fromkeys(q.get("stage_id") for q in plan) if sid},
            global_reflection_questions=0, reflection_in_follow_up=True,
            max_follow_ups_per_question=2, min_dialogue_rounds=0, follow_ups_count_as_main=False,
            done_rule="只问已确认完成的阶段；阶段一、二各3题，阶段三、四各2题。讲清楚就反馈换题，不清楚时用小例子引导，最多2轮延伸；AI反思融入末题，不增主问题。")
    if spec.get("interview", {}).get("plan_version", 0) >= 8:
        return dict(required_high_priority_completed=True, max_main_questions=len(plan),
            main_questions_per_stage_min=3, main_questions_per_stage_max=4,
            main_questions_by_stage={sid: sum(q.get("stage_id") == sid for q in plan)
                for sid in dict.fromkeys(q.get("stage_id") for q in plan) if sid},
            global_reflection_questions=0, reflection_in_follow_up=True,
            max_follow_ups_per_question=3, min_dialogue_rounds=2, follow_ups_count_as_main=False,
            done_rule="只问已确认完成的阶段；阶段一、二各4题，阶段三、四各3题。AI与独立验证反思融入最后一题延伸，最多3轮，不增加主问题；题单完成即结束。")
    compact = spec.get("interview", {}).get("plan_version", 0) >= 7
    return dict(required_high_priority_completed=True, max_main_questions=len(plan),
                main_questions_per_stage_min=4 if compact else 5, main_questions_per_stage_max=4 if compact else 6,
                global_reflection_questions=1 if compact and any(q.get("id") == "ai_reflection" for q in plan) else 0,
                max_follow_ups_per_question=spec.get("interview", {}).get("max_follow_ups_per_question", 3),
                follow_ups_count_as_main=False,
                min_dialogue_rounds=spec.get("interview", {}).get("min_dialogue_rounds", 0),
                done_rule=("每阶段4个主问题：亮点与设计取舍、不足与验证、改进与反思、相关基本原理；"
                           "最后另加1道全局AI使用与独立验证反思题。每题后互动2至3轮，延伸不计主问题。" if compact else
                           "每阶段5至6个主问题，以报告亮点、设计取舍、不足和改进为主，少量相关原理与AI反思；每题后互动2至3轮，延伸不计主问题。"))


def _ensure_stage_question(plan: list[dict], template: dict, reviewed: dict) -> None:
    sid = template["id"]
    existing = [q for q in plan if q["stage_id"] == sid and q["category"] == "implementation"]
    if existing:
        for question in existing:
            question.update(required=True, priority="high")
        return
    required_tasks = [task for task in reviewed["tasks"] if not task["optional"]]
    has_implementation = any(task["status"] in {"met", "partial"} for task in required_tasks)
    candidates = [question for task in required_tasks for question in task["verification_questions"] if question.strip()]
    evidence = [item for task in required_tasks for item in task["evidence"] if item.strip()]
    focus = (template.get("oral_focus") or ["说明本阶段的完成范围、实现方法和测试"])[0]
    if has_implementation:
        question_text = candidates[0] if candidates else f"关于{template['name']}，请结合自己提交的代码说明：{focus}。"
    else:
        question_text = (f"本次材料中尚未找到{template['name']}的充分实现证据。请确认这一阶段是否完成；"
                         f"如果已完成，请结合自己的代码说明：{focus}，并指出源码与测试；如果尚未完成，请如实说明进度。")
    qid = f"required_{sid}"
    while any(question["id"] == qid for question in plan):
        qid += "_required"
    plan.append(Question(id=qid, stage_id=sid, category="implementation", required=True,
                         priority="high", focus=focus, question=question_text,
                         sufficient_answer_criteria=["明确完成范围；已完成部分结合实际代码和测试解释，未完成部分如实说明"],
                         evidence_hint="；".join(evidence) if evidence else "尚无充分源码证据，先核实完成范围").model_dump())

def validate_analysis(data: dict, spec: dict, stage_id: str) -> dict:
    result = Analysis.model_validate(data).model_dump()
    expected = {s["id"]: s for s in selected_stages(spec, stage_id)}
    actual = {s["stage_id"]: s for s in result["stage_assessments"]}
    if len(actual) != len(result["stage_assessments"]) or set(actual) != set(expected):
        raise ValueError("分析必须覆盖所选范围全部阶段，不得重复、遗漏或添加阶段。")
    required_scores = []
    for sid, template in expected.items():
        reviewed = actual[sid]
        tasks = {t["task_id"]: t for t in reviewed["tasks"]}
        if len(tasks) != len(reviewed["tasks"]) or set(tasks) != {t["id"] for t in template["tasks"]}:
            raise ValueError(f"阶段 {sid} 必须逐项覆盖全部必做与选做任务。")
        scores = []
        for criterion in template["tasks"]:
            review = tasks[criterion["id"]]
            review["title"] = criterion["title"]
            review["optional"] = criterion["optional"]
            if review["status"] in {"missing", "insufficient_evidence"}:
                review["score"] = 0
            if review["status"] in {"met", "partial"} and not any(e.strip() for e in review["evidence"]):
                raise ValueError("声称满足或部分满足的任务必须提供证据。")
            if not criterion["optional"]:
                scores.append(review["score"])
                required_scores.append(review["score"])
        reviewed["completion_score"] = round(sum(scores) / len(scores), 1) if scores else 0
        reviewed["stage_name"] = template["name"]
        if not is_compiler_progress(spec):
            _ensure_stage_question(result["question_plan"], template, reviewed)
    ids = [q["id"] for q in result["question_plan"]]
    if len(ids) != len(set(ids)):
        raise ValueError("提问计划问题ID重复。")
    result["preliminary_assignment_score"] = round(sum(required_scores) / len(required_scores), 1) if required_scores else None
    result["scoring_scope"] = "全部实验与课设阶段" if stage_id == "all" else next((s["name"] for s in expected.values()), "当前作业")
    if not expected:
        result["scoring_scope"] = "当前课程作业"
    if is_compiler_progress(spec):
        result["stage_assessments"] = [actual[sid] for sid in expected]
        result["stage_progress"] = compiler_progress(result["stage_assessments"], spec)
        result["preliminary_assignment_score"] = result["stage_progress"]["baseline_score"]
        result["scoring_scope"] = "当前提交的编译器四阶段进度"
        result["grading_policy"] = dict(spec["grading"], version=2)
        result["interview_policy"] = spec["interview"]
        result["question_plan"] = compiler_question_plan(result, spec)
    return result

def choice_only_answer(event: dict) -> bool:
    from backend.app.services.interview import selected_option
    answer = event.get("answer", "")
    if event.get("question_type") == "choice":
        explanation = answer
        for option in event.get("options", []):
            explanation = explanation.replace(option, "")
        explanation = re.sub(r"[\s，。,.!?！？:：]", "", explanation)
        if selected_option(answer, event.get("options", [])) and (
                len(explanation) < 12 or not re.search(r"因为|所以|例如|比如|先|再|如果|我的|我会|测试", explanation)):
            return True
    return False


def independent_answer(event: dict) -> bool:
    # Reading a supplied option back is recognition, even when the model says clear.
    if choice_only_answer(event) or event.get("choice_correct") is False:
        return False
    return (event.get("understanding_source") != "model" or event.get("understanding") == "clear") and (
        event.get("kind") == "main" or event.get("kind") == "dialogue" and event.get("assistance") == "none") and (
        not explicitly_unknown(event.get("answer", ""))) and (len(event.get("answer", "").strip()) >= 4 or
        event.get("understanding") == "clear" and len(event.get("answer", "").strip()) >= 2)


def finalize_assessment(data: dict, question_plan: list[dict], records: list[dict], scope: str,
                        analysis: dict | None = None) -> dict:
    result = FinalAssessment.model_validate(data).model_dump()
    record_map = {r["id"]: r for r in records}
    coverage = {c["question_id"]: c for c in result["question_coverage"]}
    if len(coverage) != len(result["question_coverage"]) or set(coverage) - {q["id"] for q in question_plan}:
        raise ValueError("总结中的问答覆盖ID不合法。")
    unknown_records = sorted({rid for item in result["question_coverage"] for rid in item["record_ids"]
                              if rid not in record_map})
    if unknown_records:
        raise ValueError(f"总结引用了不存在的问答记录ID：{unknown_records}。逐字复制合法ID，不得拼接：{list(record_map)}")
    evidence_questions = {event["record_id"]: event.get("question_id")
                          for event in (analysis or {}).get("interview_evidence", []) if event.get("record_id")}
    if any(evidence_questions.get(rid, item["question_id"]) != item["question_id"]
           for item in result["question_coverage"] for rid in item["record_ids"]):
        raise ValueError("提示和回答必须归属于对应主问题，不能将别题记录当成本题覆盖。")
    missing = []
    used_records: set[str] = set()
    for question in question_plan:
        if not question.get("required", True):
            continue
        item = coverage.get(question["id"])
        if not item or not item["answered"] or not item["record_ids"] or any(
            rid not in record_map or not record_map[rid]["answer"].strip() or not record_map[rid]["question"].strip()
            for rid in item["record_ids"]
        ):
            missing.append(question["id"])
        elif not (set(item["record_ids"]) - used_records):
            # One answer cannot silently stand in for every separate required question.
            missing.append(question["id"])
        else:
            used_records.update(item["record_ids"])
    total = 0.0
    progress_mode = bool(analysis and analysis.get("grading_policy", {}).get("mode") == "milestone_adjustment")
    for component, weight in {"assignment": 60, "oral_defense": 30, "reflection": 10}.items():
        if not progress_mode and (result[component]["score"] is None or not result[component]["evidence"]):
            raise ValueError(f"{component}必须给出评分及证据。")
        result[component]["weight"] = weight
        points = round((result[component]["score"] or 0) * weight / 100, 2)
        result[component]["weighted_points"] = points
        total += points
    result["final_score"] = round(total, 1) if not missing else None
    result["status"] = "final" if not missing else "insufficient_qa"
    result["missing_required_questions"] = missing
    result["scoring_scope"] = scope
    result["grading_note"] = "作业60% + 实现理解与答辩30% + 学习反思10%；系统补充建议，供教师复核。"
    if analysis and analysis.get("grading_policy", {}).get("mode") == "milestone_adjustment":
        if result["theory"] is None or result["code_familiarity"] is None:
            raise ValueError("四阶段评价必须分别提供理论掌握和自己代码熟悉度的分数与实际问答证据。")
        policy = analysis["grading_policy"]
        progress = analysis["stage_progress"]
        baseline = progress["baseline_score"]
        result["assignment"].update(score=baseline, weight=0, weighted_points=baseline,
                                    rationale=f"{progress['stage_name']}；作业进度基准由系统计算，未完成后续阶段不平均扣分。")
        adjusted = baseline
        for component, factor in [("theory", policy["theory_factor"]),
                                  ("code_familiarity", policy["code_familiarity_factor"]),
                                  ("reflection", policy["ai_reflection_factor"])]:
            eligible_ids = component_record_ids(analysis, question_plan, records, coverage, component)
            if not eligible_ids:
                result[component].update(score=None, assessment_status="not_assessed", evidence=[], adjustment=0,
                    weight=factor * 100, weighted_points=0,
                    rationale="本轮尚未获得本维度的实际回答，标记为未考察；不以其他问题的表现推断，也不按零分扣分。")
                continue
            cited = {rid for rid in record_map if any(re.search(r"(?<![\w])" + re.escape(rid) + r"(?![\w])", evidence)
                     for evidence in result[component]["evidence"])}
            unknown = {rid for evidence in result[component]["evidence"] for rid in re.findall(r"\b[0-9a-f]{32}\b", evidence)
                       if rid not in record_map}
            if not cited or cited - eligible_ids or unknown or result[component]["score"] is None:
                raise ValueError(f"{component}必须引用本维度的实际问答记录ID并给出分数；合法ID：{sorted(eligible_ids)}。")
            result[component]["assessment_status"] = "assessed"
            relevant = [record_map[rid]["answer"] for rid in eligible_ids]
            events = [event for event in analysis.get("interview_evidence", [])
                      if event.get("record_id") in eligible_ids]
            if events:
                relevant = [event.get("answer", "") for event in events if event.get("answer", "").strip()]
            if relevant and all(explicitly_unknown(answer) for answer in relevant):
                result[component]["score"] = min(20, result[component]["score"])
                result[component]["rationale"] += "；本维度实际回答均明确表示不会/不了解，不能据此认定掌握。"
            independent = [event for event in events if independent_answer(event)]
            if events and not independent:
                explanations = [event for event in events if event.get("kind") in {"main", "hint", "dialogue"}
                    and event.get("choice_correct") is not False and not explicitly_unknown(event.get("answer", ""))
                    and not choice_only_answer(event)
                    and len(re.sub(r"[\s，。,.!?！？]", "", event.get("answer", ""))) >= 12]
                recognized = any(event.get("choice_correct") is True or event.get("kind") == "dialogue" and
                                 event.get("understanding") == "clear" and not explicitly_unknown(event.get("answer", ""))
                                 for event in events)
                cap = 80 if explanations else 65 if recognized else 20
                result[component]["score"] = min(cap, result[component]["score"])
                result[component]["rationale"] += ("；本维度只有提示后的解释，不能视为独立说明。" if explanations else
                    "；本维度仅有选项识别证据，不能视为独立理解。" if recognized else
                    "；提示后仍未提供可核实的理解证据。")
            adjustment = round((result[component]["score"] - policy["reference_score"]) * factor, 2)
            result[component].update(adjustment=adjustment, weight=factor * 100, weighted_points=adjustment)
            adjusted += adjustment
        unassessed = [key for key in ["theory", "code_familiarity", "reflection"] if result[key]["score"] is None]
        result["unassessed_components"] = unassessed
        technical_scores = [result[key]["score"] for key in ["theory", "code_familiarity"]]
        result["oral_defense"]["score"] = round(sum(technical_scores) / 2, 1) if all(s is not None for s in technical_scores) else None
        ceiling = progress["score_ceiling"]
        if result["code_familiarity"]["score"] is not None and result["code_familiarity"]["score"] < policy["low_familiarity_threshold"]:
            ceiling = min(ceiling, policy["low_familiarity_ceiling"])
        familiarity_score = result["code_familiarity"]["score"] or 0
        result["familiarity"] = ("熟悉" if familiarity_score >= 85 else "基本熟悉" if familiarity_score >= 65
                                 else "部分熟悉" if familiarity_score >= 40 else "证据不足")
        result["final_score"] = round(max(0, min(ceiling, adjusted)), 1) if not missing and not unassessed else None
        result["status"] = "final" if result["final_score"] is not None else "insufficient_qa"
        result["grading_mode"] = "milestone_adjustment"
        if analysis.get("interview_evidence"):
            events = [event for event in analysis["interview_evidence"] if event.get("record_id") in record_map]
            result["assistance_summary"] = dict(
                independent_main_answers=sum(independent_answer(event) for event in events),
                guidance_answers=sum(event.get("kind") == "hint" or event.get("kind") == "dialogue" and
                                     event.get("assistance") != "none" for event in events),
                correct_choices=sum(event.get("choice_correct") is True for event in events))
        result["stage_progress"] = progress
        result["grading_note"] = ("四阶段进度基准 + 0.20×(理论−80) + 0.25×(代码熟悉−80) + 0.05×(AI反思−80)，"
                                  "遵守阶段分数上限；代码熟悉不足40时最高69。不知道计为已回答但不计为掌握；未考察维度不推断给分，"
                                  "证据不足时不生成最终分，供教师复核。")
    return result


def component_record_ids(analysis: dict, plan: list[dict], records: list[dict], coverage: dict,
                         component: str) -> set[str]:
    """Only actual answers in the relevant topic may support a component."""
    valid = {r["id"] for r in records if r.get("question", "").strip() and r.get("answer", "").strip()}
    categories = {dict(theory="theory", code_familiarity="implementation", reflection="ai_experience")[component]}
    events = analysis.get("interview_evidence", [])
    if events:
        return {e["record_id"] for e in events if e.get("record_id") in valid and e.get("category") in categories}
    return {rid for q in plan if q.get("category") in categories
            for rid in coverage.get(q["id"], {}).get("record_ids", []) if rid in valid}
