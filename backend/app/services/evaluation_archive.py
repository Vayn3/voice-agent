"""Opt-in Markdown snapshots. Each analysis and interview has its own immutable identity."""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import unicodedata
from datetime import datetime
from pathlib import Path

from backend.app.models import ReportSession

ARCHIVE_DIR = Path(__file__).resolve().parents[3] / "data" / "student-evaluations"

# An interview receives assignment evidence only, never a previous student's/round's answers or grade.
INTERVIEW_KEYS = {"final_assessment", "voice_qa_summary", "voice_interview", "voice_interview_history",
                  "interview_evidence", "previous_interviews", "legacy_evaluation", "voice_transcript",
                  "_markdown_export", "_voice_error", "_analysis_progress", "classroom_check"}


def analysis_snapshot(result: dict) -> dict:
    import copy
    snapshot = copy.deepcopy({key: value for key, value in result.items() if key not in INTERVIEW_KEYS})
    if "question_plan" in snapshot:
        snapshot["question_plan"] = [q for q in snapshot["question_plan"] if q.get("interview_focus") != "classroom_check"]
    snapshot["interview_policy_updated"] = False
    return snapshot


def safe_label(value: str) -> str:
    value = unicodedata.normalize("NFKC", value)
    return re.sub(r"[^\w\-\u3400-\u9fff]+", "_", value, flags=re.UNICODE).strip("_.")[:64] or "unnamed"


def archive_path(session: ReportSession) -> Path:
    identity = session.student_number or session.student_user_id or session.student_name.strip()
    digest = hashlib.sha256(f"{session.course_id or session.course_name}:{identity}".encode()).hexdigest()[:10]
    student = f"{safe_label(session.student_number + '_' + session.student_name)}_{digest}"
    course = safe_label(f"{session.course_name}_{session.course_id or 'course'}")
    source_id = session.source_analysis_id or session.id
    # UUIDs come from the server, but validate rather than allowing caller-controlled path components.
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", source_id) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", session.id):
        raise ValueError("无效的评价编号")
    target = ARCHIVE_DIR / course / student / f"analysis_{source_id}" / (
        f"round_{session.id}.md" if session.source_analysis_id else "analysis.md")
    if not target.resolve().is_relative_to(ARCHIVE_DIR.resolve()):
        raise ValueError("无效的评价目录")
    return target


def fenced(text: str, language: str = "") -> str:
    fence = "`" * max(3, max((len(s) for s in re.findall(r"`+", text)), default=0) + 1)
    return f"{fence}{language}\n{text}\n{fence}"


def render_markdown(session: ReportSession, qa_records: list[dict]) -> str:
    result = session.result or {}
    analysis = analysis_snapshot(result)
    final = result.get("final_assessment") or {}
    lines = [f"# {session.student_name} · 学生实验评价", "",
             f"- 学号：{session.student_number or '未填写'}", f"- 课程：{session.course_name}",
             f"- 作业：{session.assignment_name}", f"- 分析编号：{session.source_analysis_id or session.id}",
             f"- 本轮编号：{session.id if session.source_analysis_id else '仅作业分析，尚未开始独立问答'}",
             f"- 创建时间：{session.created_at.isoformat(timespec='seconds')}",
             f"- 分析状态：{session.status.value}", f"- 问答状态：{session.round_state or '未开始'}",
             f"- 导出时间：{datetime.now().isoformat(timespec='seconds')}", "", "## 作业分析", "", "### 提交文件", ""]
    for item in session.submission_files:
        lines.append(f"- {item['name']}（{item.get('kind', '')}，{item.get('size', 0)} 字节）")
    if session.error:
        lines += ["", "### 分析错误", "", session.error]
    brief = analysis.get("report_brief") or {}
    lines += ["", "### 材料审查概述", "", str(brief.get("topic", "分析尚未完成"))]
    for key, title in [("core_claims", "报告主要内容"), ("methods_or_evidence", "方法与证据")]:
        if brief.get(key):
            lines += ["", title + "：", ""] + ["- " + str(item) for item in brief[key]]
    progress = analysis.get("stage_progress") or {}
    if progress:
        lines += ["", f"完成阶段：{progress.get('stage_name', '')}；进度基准：{progress.get('baseline_score', '')} 分。"]
    for stage in analysis.get("stage_assessments", []):
        lines += ["", f"### {stage.get('stage_name', stage.get('stage_id', '阶段'))}", "", str(stage.get("conclusion", ""))]
        for task in stage.get("tasks", []):
            status = {"met": "满足", "partial": "部分满足", "missing": "未完成", "insufficient_evidence": "证据不足"}.get(task.get("status"), "待核实")
            lines += ["", f"#### {task.get('title', task.get('task_id', '任务'))}", "",
                      f"完成情况：{status}；材料完成度：{task.get('score', '')}/100", "",
                      str(task.get("implementation_details", "")), "",
                      "证据：" + "；".join(task.get("evidence") or [])]
            for key, title in [("strengths", "优点"), ("weaknesses", "不足与待核实内容")]:
                if task.get(key):
                    lines += ["", title + "：", ""] + ["- " + str(item) for item in task[key]]
            tests = list(dict.fromkeys(str(test) for review in analysis.get("file_reviews", [])
                for finding in review.get("findings", []) if finding.get("task_id") == task.get("task_id")
                for test in finding.get("tests", [])))
            if tests:
                lines += ["", "提交材料中的测试线索（未代表平台实际运行）：", ""] + ["- " + test for test in tests]
    if analysis.get("teacher_attention"):
        lines += ["", "### 教师关注点", ""] + ["- " + str(item) for item in analysis["teacher_attention"]]
    lines += ["", "以上为静态材料审查；报告声明和测试文件的存在，不等于本平台已经执行验证。", "", "## 原始问答记录", ""]
    transcript = result.get("voice_transcript") or []
    if transcript:
        for index, message in enumerate(transcript, 1):
            role = {"teacher": "语音助教", "student": "学生", "system": "系统"}.get(message.get("role"), "系统")
            lines += [f"### {index}. {role} · {message.get('created_at', '')}", "", fenced(str(message.get("text", ""))), ""]
    elif qa_records:
        for index, record in enumerate(qa_records, 1):
            lines += [f"### 问答 {index}", "", "助教：", fenced(record["question"]), "", "学生：", fenced(record["answer"]), ""]
    else:
        lines += ["尚无语音问答记录。", ""]
    lines += ["## 问答点评", ""]
    events = {e.get("record_id"): e for e in result.get("interview_evidence", []) if e.get("record_id")}
    plan = {q["id"]: q for q in result.get("question_plan", [])}
    feedback = (result.get("voice_interview") or {}).get("teaching_feedback", [])
    groups: dict[str, list[tuple[int, dict, dict]]] = {}
    for index, record in enumerate(qa_records, 1):
        event = events.get(record.get("id"), {})
        groups.setdefault(event.get("question_id") or f"record-{index}", []).append((index, record, event))
    main_number = 0
    for qid, answers in groups.items():
        question = plan.get(qid, {})
        classroom = question.get("classroom_context")
        if not classroom:
            main_number += 1
        title = ("课堂知识检查：" + question["focus"] if classroom else
                 f"主问题 {main_number}：{question.get('focus') or '作业理解与答辩'}")
        lines += [f"### {title}", "",
                  str(question.get("question") or answers[0][1]["question"]), "",
                  f"本题保留 {len(answers)} 条实际回答，以下点评仅依据本轮已记录内容。", ""]
        if classroom:
            lines += [f"课件出处：{classroom['source_file']} · PDF第{'、'.join(map(str,classroom['pages']))}页。", "",
                      "参考要点：" + classroom["reference_answer"], "",
                      "本题仅检查课堂理论知识，不作为作业实现或本人完成的证据。", ""]
        for index, record, event in answers:
            kind = "主问题回答" if event.get("kind") == "main" else "延伸交流回答" if event else "回答"
            if event.get("category") == "ai_experience":
                kind += "（AI使用与独立验证反思）"
            support = {"hint": "此前获得线索提示", "explanation": "此前已得到关键解释", "none": "此前未提供答案性帮助"}.get(event.get("assistance"), "")
            lines += [f"- 原始问答第 {index} 条：{kind}" + (f"；{support}。" if support else "。")]
        comments = [f for f in feedback if f.get("question_id") == qid and f.get("feedback")]
        if comments:
            lines += ["", "互动过程中的具体反馈：", ""] + ["- " + str(f["feedback"]) for f in comments]
        else:
            lines += ["", "未保存独立的逐题点评，不补写未发生的反馈；具体掌握程度结合下文维度评价复核。"]
        lines += [""]
    if not groups:
        lines += ["尚无实际回答，不能据作业材料推断答辩掌握程度。", ""]
    lines += ["## 总体总结分析", ""]
    if final:
        score = final.get("final_score")
        lines += [f"综合得分：{score if score is not None else '证据不足，待教师复核'}", "",
                  str(final.get("summary") or result.get("voice_qa_summary", "")), ""]
        for key, title in [("theory", "理论掌握"), ("code_familiarity", "自己作业与方法的熟悉度"), ("reflection", "AI 使用与反思")]:
            component = final.get(key) or {}
            if component:
                score_label = component.get('score') if component.get('score') is not None else '未考察'
                lines += [f"- {title}：{score_label}；{component.get('rationale', '')}"]
        for key, title in [("strengths", "已体现的优点"), ("weaknesses", "仍欠缺的理解与证据"), ("improvements", "后续改进建议")]:
            if final.get(key):
                lines += ["", "### " + title, ""] + ["- " + str(item) for item in final[key]]
        if final.get("familiarity_rationale"):
            lines += ["", "对自己作业的熟悉程度：" + str(final["familiarity_rationale"])]
        if final.get("missing_required_questions"):
            lines += ["", f"仍有 {len(final['missing_required_questions'])} 个主问题缺少有效问答覆盖，本轮结论不能替代完整答辩。"]
        if final.get("grading_note"):
            lines += ["", str(final["grading_note"])]
        lines += ["", "以上为本轮实际材料与问答支持的评价建议，供教师复核。未问到的内容不推定掌握，也不按零分扣分。"]
    else:
        lines += [str(result.get("voice_qa_summary") or "尚未生成本轮总结评分；已有分析和文字记录已保存。")]
    if result.get("_voice_error"):
        lines += ["", "本轮错误：", str(result["_voice_error"])]
    return "\n".join(lines)


def write_archive(session: ReportSession, qa_records: list[dict]) -> Path:
    target = archive_path(session)
    target.parent.mkdir(parents=True, exist_ok=True)
    content = render_markdown(session, qa_records)
    # Atomic replacement prevents half-written Markdown during repeated saves/downloads.
    fd, temporary = tempfile.mkstemp(prefix=".evaluation-", dir=target.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as stream:
            stream.write(content)
        os.replace(temporary, target)
    finally:
        if os.path.exists(temporary):
            os.unlink(temporary)
    return target
