"""Opt-in Markdown snapshots. Each analysis and interview has its own immutable identity."""
from __future__ import annotations

import hashlib
import json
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
                  "_markdown_export", "_voice_error", "_analysis_progress"}


def analysis_snapshot(result: dict) -> dict:
    import copy
    snapshot = copy.deepcopy({key: value for key, value in result.items() if key not in INTERVIEW_KEYS})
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
             f"- 导出时间：{datetime.now().isoformat(timespec='seconds')}", "", "## 作业要求", "",
             session.assignment_requirements, "", "## 提交文件", ""]
    for item in session.submission_files:
        lines.append(f"- {item['name']}（{item.get('kind', '')}，{item.get('size', 0)} 字节）")
    if session.error:
        lines += ["", "## 分析错误", "", session.error]
    lines += ["", "## 作业分析", "", str((analysis.get("report_brief") or {}).get("topic", "分析尚未完成"))]
    progress = analysis.get("stage_progress") or {}
    if progress:
        lines += ["", f"完成阶段：{progress.get('stage_name', '')}；进度基准：{progress.get('baseline_score', '')} 分。"]
    for stage in analysis.get("stage_assessments", []):
        lines += ["", f"### {stage.get('stage_name', stage.get('stage_id', '阶段'))}", "", str(stage.get("conclusion", ""))]
        for task in stage.get("tasks", []):
            lines += ["", f"#### {task.get('title', task.get('task_id', '任务'))}", "",
                      f"完成情况：{task.get('status', '')}；分数：{task.get('score', '')}", "",
                      str(task.get("implementation_details", "")), "",
                      "证据：" + "；".join(task.get("evidence") or [])]
    lines += ["", "## 本轮完整语音文字记录", ""]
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
    lines += ["## 总结与综合评分", ""]
    if final:
        score = final.get("final_score")
        lines += [f"综合得分：{score if score is not None else '证据不足，待教师复核'}", "",
                  str(final.get("summary") or result.get("voice_qa_summary", "")), ""]
        for key, title in [("theory", "理论掌握"), ("code_familiarity", "代码熟悉度"), ("reflection", "AI 使用与反思")]:
            component = final.get(key) or {}
            if component:
                score_label = component.get('score') if component.get('score') is not None else '未考察'
                lines += [f"- {title}：{score_label}；{component.get('rationale', '')}"]
    else:
        lines += ["尚未生成本轮总结评分；已有分析和文字记录已保存。"]
    if result.get("_voice_error"):
        lines += ["", "本轮错误：", str(result["_voice_error"])]
    # Keep every original field, including per-file reviews, evidence, prompts and score details.
    appendix = {key: value for key, value in result.items() if key != "_markdown_export"}
    lines += ["", "## 完整结构化分析与本轮评分（JSON）", "", fenced(json.dumps(appendix, ensure_ascii=False, indent=2), "json"),
              "", "## 完整问答评分证据（JSON）", "", fenced(json.dumps(qa_records, ensure_ascii=False, indent=2), "json"), ""]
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
