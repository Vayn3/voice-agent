"""Task-specific transport views; saved analysis and grading evidence stay intact."""
from __future__ import annotations

import json


def compact_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def pick(value: dict, keys) -> dict:
    return {key: value[key] for key in keys if key in value}


def unique(values: list) -> list:
    seen = set()
    result = []
    for value in values:
        key = json.dumps(value, ensure_ascii=False, sort_keys=True)
        if key not in seen:
            seen.add(key)
            result.append(value)
    return result


def rubric_stages(stages: list[dict]) -> list[dict]:
    """Retain every teacher task/requirement; omit migration and oral-host metadata."""
    return [dict({key: value for key, value in stage.items() if key not in {"tasks", "includes_labs", "oral_focus", "legacy_ids"}},
                 tasks=[{key: value for key, value in task.items() if key != "legacy_ids"}
                        for task in stage.get("tasks", [])]) for stage in stages]


def coaching_evidence(question: dict, analysis: dict) -> str:
    if question.get("classroom_context"):
        return compact_json(pick(question["classroom_context"],
            ("chapter", "chapter_title", "source_file", "pages", "reference_answer", "hint")))
    context = question.get("report_context")
    if context:
        if question.get("interview_focus") == "ai_reflection":
            # Personal judgment, tool use and verification habits are the topic;
            # register/algorithm details distract the coach into a technical quiz.
            return compact_json(pick(context, ("task_title", "evidence_basis", "source_refs")))
        if question.get("learning_goal"):
            facts = pick(context, ("task_title", "task_status", "evidence_basis", "strengths", "weaknesses"))
            facts["learning_goal"] = question["learning_goal"]
            facts["method"] = (context.get("implementation_details") or context.get("report_summary", ""))[:600]
            return compact_json(facts)
        # The observation repeats one of these fields; caution is already a rule.
        facts = pick(context, ("task_title", "task_status", "evidence_basis", "source_refs",
                               "strengths", "weaknesses", "tests"))
        # Prefer the actual file finding. The stage-level paraphrase is useful
        # only when no specific implementation detail was saved.
        facts["design"] = context.get("implementation_details") or context.get("report_summary", "")
        return compact_json(facts)
    task = next((task for stage in analysis.get("stage_assessments", []) for task in stage.get("tasks", [])
                 if task.get("task_id") == question.get("task_id")), {})
    return compact_json(pick(task, ("title", "status", "implementation_details", "evidence", "strengths", "weaknesses")))


def summary_context(analysis: dict, records: list[dict]) -> dict:
    """One task verdict, one question directory, one canonical copy of each answer.

    No text truncation: final task evidence and actual questions/answers remain
    complete. Detailed per-file reviews remain saved for drill-down. Old analyses
    without task verdicts still need those reviews as their primary evidence.
    """
    stages = []
    for stage in analysis.get("stage_assessments", []):
        tasks = []
        for task in stage.get("tasks", []):
            item = pick(task, ("task_id", "title", "optional", "status", "score", "implementation_details",
                               "evidence", "strengths", "weaknesses"))
            tests = [test for review in analysis.get("file_reviews", []) for finding in review.get("findings", [])
                     if finding.get("task_id") == task.get("task_id") for test in finding.get("tests", [])]
            if tests:
                item["test_evidence"] = unique(tests)
            tasks.append(item)
        stages.append(dict(pick(stage, ("stage_id", "stage_name", "conclusion")), tasks=tasks))
    assignment = pick(analysis, ("report_brief", "scoring_scope", "teacher_attention"))
    assignment["stage_assessments"] = stages
    assignment["stage_progress"] = pick(analysis.get("stage_progress", {}),
        ("stage_index", "stage_name", "baseline_score", "score_ceiling"))
    if not any(stage["tasks"] for stage in stages):
        assignment["file_reviews"] = analysis.get("file_reviews", [])
    coverage = [pick(item, ("name", "kind", "status", "error")) for item in analysis.get("file_coverage", [])]
    if coverage:
        assignment["file_coverage"] = coverage
    catalog = [pick(q, ("id", "stage_id", "task_id", "category", "required", "question_type", "choice_evaluation",
                        "interview_focus", "learning_goal", "classroom_context", "question", "options", "correct_option")) for q in analysis.get("question_plan", [])]
    events = {event.get("record_id"): event for event in analysis.get("interview_evidence", []) if event.get("record_id")}
    answers = []
    for record in records:
        answer = pick(record, ("id", "question", "answer"))
        # Use DB question/answer as the sole text source, not copied event text.
        event = events.get(record["id"], {})
        answer.update(pick(event, ("question_id", "category", "kind", "guidance_level", "assistance",
                                  "selected_option", "choice_correct")))
        answers.append(answer)
    return dict(assignment=assignment, question_catalog=catalog, answers=answers)


def recorded_coverage(analysis: dict, records: list[dict]) -> list[dict] | None:
    """Coverage is factual bookkeeping when the backend recorded question IDs."""
    if not analysis.get("interview_evidence"):
        return None  # Old free-form sessions still require semantic matching.
    plan_ids = {q["id"] for q in analysis.get("question_plan", [])}
    valid_ids = {r["id"] for r in records if r.get("question", "").strip() and r.get("answer", "").strip()}
    groups = {qid: [] for qid in plan_ids}
    assigned = {}
    for event in analysis["interview_evidence"]:
        rid, qid = event.get("record_id"), event.get("question_id")
        if rid not in valid_ids:
            continue
        if qid not in plan_ids or rid in assigned and assigned[rid] != qid:
            raise ValueError("实际问答记录与主问题的关联不合法。")
        assigned[rid] = qid
        if rid not in groups[qid]:
            groups[qid].append(rid)
    return [dict(question_id=q["id"], answered=bool(groups[q["id"]]), record_ids=groups[q["id"]])
            for q in analysis.get("question_plan", [])]
