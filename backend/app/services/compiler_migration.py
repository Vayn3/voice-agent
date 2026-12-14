"""Map historical seven-part reviews to four stages without erasing evidence."""
from __future__ import annotations

from copy import deepcopy

from backend.app.services.assessment import Question, compiler_coverage_threshold, compiler_question_plan, validate_analysis
from backend.app.services.prompt_templates import build_voice_prompt
from backend.app.services.report_interview import PLAN_VERSION, plan_fingerprint, reduce_saved_report_plan, simplify_saved_plan

MIGRATION_NOTES = ["已按四阶段映射旧审查，未重新调用模型；旧版未审查的内容仍标为证据不足。",
                   "当前只按已实现进度和有限答辩评价；原评分与原审查意见完整保存在历史评价中。"]


def migrate_analysis(original: dict, spec: dict, *, course_name: str, previous_spec: dict,
                     previous_stage: str, previous_requirements: str) -> dict:
    if original.get("grading_policy", {}).get("version") == 2:
        if original.get("interview_policy", {}).get("control_mode") != spec["interview"]["control_mode"] or original.get("interview_policy", {}).get("plan_version") != spec["interview"]["plan_version"] or (
                original.get("legacy_evaluation") and original.get("teacher_attention") != MIGRATION_NOTES):
            updated = deepcopy(original)
            if original.get("final_assessment") and original.get("interview_policy", {}).get("plan_version") != spec["interview"]["plan_version"]:
                updated.setdefault("previous_interviews", []).append(dict(
                    interview_policy=deepcopy(original.get("interview_policy", {})),
                    question_plan=deepcopy(original.get("question_plan", [])),
                    final_assessment=deepcopy(original["final_assessment"]),
                    voice_qa_summary=original.get("voice_qa_summary", "")))
                updated["interview_policy_updated"] = True
            previous_version = original.get("interview_policy", {}).get("plan_version")
            retained = None
            if spec["interview"].get("plan_version") == PLAN_VERSION:
                if previous_version in {9, 10}:
                    retained = reduce_saved_report_plan(original)
                if retained is None and previous_version in {6, 7, 8, 9, 10}:
                    retained = simplify_saved_plan(original)
            updated["question_plan"] = retained if retained is not None else compiler_question_plan(updated, spec)
            if retained is not None:
                ids = {q["id"] for q in retained}
                generation = deepcopy(original.get("_interview_plan_generation", {}))
                if generation.get("manual_curated_ids"):
                    generation["previous_manual_curated_ids"] = generation.pop("manual_curated_ids")
                for key in ("rejected_question_ids",):
                    if key in generation:
                        generation[key] = [qid for qid in generation[key] if qid in ids]
                generation.update(version=PLAN_VERSION, status="simplified", source_plan_version=original["interview_policy"]["plan_version"],
                    source_fingerprint=plan_fingerprint(retained),
                    removed_question_ids=[q["id"] for q in original["question_plan"] if q["id"] not in ids])
                updated["_interview_plan_generation"] = generation
            updated["interview_policy"] = deepcopy(spec["interview"])
            updated["coverage_threshold"] = compiler_coverage_threshold(updated["question_plan"], spec)
            updated["voice_qa_prompt"] = build_voice_prompt(updated, course_name)
            if updated.get("legacy_evaluation"):
                updated["teacher_attention"] = list(MIGRATION_NOTES)
            return updated
        return original
    source = {task["task_id"]: task for stage in original.get("stage_assessments", []) for task in stage.get("tasks", [])}
    stages = []
    for stage in spec["stages"]:
        tasks = []
        for criterion in stage["tasks"]:
            candidates = [source[tid] for tid in criterion.get("legacy_ids", []) if tid in source]
            best = max(candidates, key=lambda t: t.get("score", 0)) if candidates else None
            task = deepcopy(best) if best else dict(status="insufficient_evidence", score=0,
                implementation_details="旧版审查未提供本项证据，不能据此认定已经实现。",
                evidence=[], strengths=[], weaknesses=["需在当前项目材料中补充核实"], verification_questions=[])
            task["task_id"] = criterion["id"]
            if best:
                task["implementation_details"] = f"沿用旧审查（{best['task_id']}）：{best['implementation_details']}"
            tasks.append(task)
        stages.append(dict(stage_id=stage["id"], stage_name=stage["name"], tasks=tasks,
                           conclusion="合并原实验与课设审查证据；基本实现进度与完整要求分别核对。"))
    reviewed = validate_analysis(dict(report_brief=original.get("report_brief") or {}, stage_assessments=stages,
        question_plan=[Question(id="migration_scope", focus="当前完成范围", question="请说明当前实现范围？").model_dump()],
        teacher_attention=list(MIGRATION_NOTES)), spec, "all")
    result = deepcopy(original)
    result.update(reviewed)
    result["legacy_evaluation"] = dict(result=deepcopy(original), assignment_spec=deepcopy(previous_spec),
                                       stage_id=previous_stage, assignment_requirements=previous_requirements)
    result.pop("final_assessment", None)
    result.pop("voice_qa_summary", None)
    result["voice_qa_prompt"] = build_voice_prompt(result, course_name)
    result["coverage_threshold"] = compiler_coverage_threshold(result["question_plan"], spec)
    return result
