from __future__ import annotations

import asyncio
import copy
import json
import logging
import shutil
import time
from datetime import datetime
from uuid import uuid4
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from threading import Lock

from fastapi import BackgroundTasks, FastAPI, File, Form, HTTPException, Query, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse
from fastapi.responses import JSONResponse
from pydantic import TypeAdapter, ValidationError

from backend.app.database import init_database
from backend.app.models import (
    AnalysisResponse,
    ArchivePreference,
    BatchStudentInput,
    InterviewCreate,
    ConfigCheckResponse,
    Course,
    CourseCreate,
    CourseDetail,
    CourseJoinRequest,
    CourseSummary,
    QARecord,
    QARecordCreate,
    ReportSession,
    SessionSummary,
    StudentCourse,
    SystemConfigIn,
    SystemConfigOut,
    UserLogin,
    UserOut,
    UserRegister,
    UserRoleUpdate,
    VoiceQASummaryResponse,
)
from backend.app.services.config_store import MissingConfigError, config_store
from backend.app.services.dashscope_analyzer import analysis_error_message, analyze_report_file, summarize_voice_qa
from backend.app.services.submission_files import SubmissionError, collect_submission, public_files
from backend.app.services.realtime_dialog import (
    DialogTranscript,
    DialogTurn,
    DIALOG_DONE_PHRASE,
    InterviewBudget,
    RealtimeConfigError,
    RealtimeDialogClient,
    build_realtime_system_prompt,
    realtime_error_message,
    provider_error_message,
    is_thinking_pause,
)
from backend.app.services.assessment import is_compiler_progress
from backend.app.services.interview import PlannedInterview
from backend.app.services.conversational_interview import ConversationalInterview
from backend.app.services.dialogue_coach import DialogueCoach
from backend.app.services.report_interview import refine_report_plan
from backend.app.services.classroom_bank import with_classroom_question
from backend.app.services.evaluation_archive import analysis_snapshot, archive_path, write_archive
from backend.app.services.evaluation_lifecycle import EvaluationUnavailable, evaluation_access, evaluation_lock
from backend.app.services.analysis_deletion import DeletionError, delete_analysis, deletion_preview
from backend.app.services.wellbeing_demo import WELLBEING_MODE, WellbeingInterview
from backend.app.store import store

BASE_DIR = Path(__file__).resolve().parents[2]
UPLOAD_DIR = BASE_DIR / "data" / "uploads"
DEMO_CONFIG = BASE_DIR / "data" / "course-demo.json"
COMPILER_DEMO_QUESTION = "你在报告里用 if 和 ifx 做了测试。为什么扫描器把 ifx 当作一个标识符？"
logger = logging.getLogger(__name__)
_analysis_workers = ThreadPoolExecutor(max_workers=2, thread_name_prefix="student-analysis")
_queued_analyses: set[str] = set()
_analysis_lock = Lock()
_archive_locks: dict[str, Lock] = {}

app = FastAPI(title="课程报告智能助教 API", version="0.2.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
    ],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.exception_handler(EvaluationUnavailable)
async def evaluation_unavailable_handler(request, exc: EvaluationUnavailable):
    return JSONResponse(status_code=exc.status, content={"detail": str(exc)})


def _summary(session: ReportSession) -> SessionSummary:
    progress = (session.result or {}).get("_analysis_progress")
    if session.status.value == "processing":
        # Older in-flight workers can finish during a graceful server update.
        # Their internal counters are unknown; never invent a completion count.
        progress = progress or dict(phase="reviewing", total_files=sum(
            item["kind"] != "excluded" for item in session.submission_files))
        progress = {**progress, "elapsed_seconds": max(progress.get("elapsed_seconds", 0),
                    round((datetime.now() - session.created_at).total_seconds()))}
    return SessionSummary(
        id=session.id,
        course_id=session.course_id,
        student_user_id=session.student_user_id,
        student_name=session.student_name,
        student_number=session.student_number,
        batch_id=session.batch_id,
        source_analysis_id=session.source_analysis_id,
        save_markdown=session.save_markdown,
        round_state=session.round_state,
        markdown_path=(session.result or {}).get("_markdown_export", {}).get("path"),
        markdown_error=(session.result or {}).get("_markdown_export", {}).get("error"),
        deletion_pending=bool((session.result or {}).get("_deletion_pending")),
        deletion_error=(session.result or {}).get("_deletion_error"),
        course_name=session.course_name,
        assignment_name=session.assignment_name,
        assignment_requirements=session.assignment_requirements,
        original_filename=session.original_filename,
        stage_id=session.stage_id,
        submission_files=public_files(session.submission_files),
        created_at=session.created_at,
        status=session.status,
        error=session.error,
        voice_qa_summary_ready=isinstance(session.result, dict) and bool(session.result.get("voice_qa_summary")),
        final_score=(session.result or {}).get("final_assessment", {}).get("final_score"),
        final_assessment_status=(session.result or {}).get("final_assessment", {}).get("status"),
        analysis_progress=progress,
    )


def _course_summary(course: Course) -> CourseSummary:
    stats = store.course_stats(course.id)
    return CourseSummary(
        id=course.id,
        name=course.name,
        teacher_name=course.teacher_name,
        teacher_user_id=course.teacher_user_id,
        assignment_name=course.assignment_name,
        assignment_requirements=course.assignment_requirements,
        assignment_spec=course.assignment_spec,
        created_at=course.created_at,
        submission_count=stats["submission_count"],
        student_count=stats["student_count"],
        analyzed_count=stats["analyzed_count"],
        summarized_count=stats["summarized_count"],
    )


def _save_markdown_if_enabled(session_id: str) -> None:
    session = store.get(session_id)
    if session is None:
        return
    with evaluation_lock(session.source_analysis_id or session.id):
        with _archive_locks.setdefault(session_id, Lock()):
            _write_current_markdown(session_id)


def _write_current_markdown(session_id: str) -> None:
    session = store.get(session_id)
    if not session or not session.save_markdown:
        return
    source = store.get(session.source_analysis_id) if session.source_analysis_id else session
    if source is None or (source.result or {}).get("_deletion_pending"):
        return
    try:
        records = [r.model_dump(mode="json") for r in store.list_qa_records(session_id)]
        path = write_archive(session, records)
        store.patch_evaluation(session_id, {"_markdown_export": {"path": str(path), "saved_at": datetime.now().isoformat(), "error": None}})
    except Exception as exc:
        logger.exception("Markdown archive failed for %s", session_id)
        store.patch_evaluation(session_id, {"_markdown_export": {"error": str(exc)}})


def _enqueue_analysis(session_id: str) -> None:
    with _analysis_lock:
        if session_id in _queued_analyses:
            return
        _queued_analyses.add(session_id)
    def run() -> None:
        try:
            _analyze_in_background(session_id)
        finally:
            with _analysis_lock:
                _queued_analyses.discard(session_id)
    _analysis_workers.submit(run)


class AnalysisCancelled(Exception):
    pass


def _analyze_in_background(session_id: str) -> None:
    with evaluation_lock(session_id):
        session = store.get(session_id)
        if session is None or (session.result or {}).get("_deletion_pending"):
            return
        store.mark_processing(session_id)

    def progress_changed(progress: dict) -> None:
        with evaluation_lock(session_id):
            current = store.get(session_id)
            if current is None or (current.result or {}).get("_deletion_pending"):
                raise AnalysisCancelled()
            store.update_analysis_progress(session_id, progress)

    try:
        config = config_store.require_private()
        result = analyze_report_file(
            file_path=session.stored_path,
            student_name=session.student_name,
            course_name=session.course_name,
            assignment_name=session.assignment_name,
            assignment_requirements=session.assignment_requirements,
            assignment_spec=session.assignment_spec,
            stage_id=session.stage_id,
            submission_files=session.submission_files,
            review_cache_dir=session.stored_path.parent / '.analysis-cache',
            config=config,
            progress_callback=progress_changed,
        )
        with evaluation_lock(session_id):
            current = store.get(session_id)
            if current is not None and not (current.result or {}).get("_deletion_pending"):
                store.mark_completed(session_id, result)
    except AnalysisCancelled:
        pass
    except Exception as exc:
        with evaluation_lock(session_id):
            current = store.get(session_id)
            if current is not None and not (current.result or {}).get("_deletion_pending"):
                logger.exception("Report analysis failed for session %s", session_id)
                store.mark_failed(session_id, analysis_error_message(exc))
    finally:
        _save_markdown_if_enabled(session_id)


@app.on_event("startup")
def startup() -> None:
    init_database()
    for session_id in store.recover_evaluations():
        _enqueue_analysis(session_id)


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/api/auth/login", response_model=UserOut)
def login(payload: UserLogin) -> UserOut:
    user = store.authenticate_user(payload.username, payload.password)
    if user is None:
        raise HTTPException(status_code=401, detail="用户名或密码错误。")
    return user


@app.post("/api/auth/register", response_model=UserOut)
def register(payload: UserRegister) -> UserOut:
    if len(payload.username.strip()) < 3:
        raise HTTPException(status_code=400, detail="用户名至少需要 3 个字符")
    if len(payload.password) < 6:
        raise HTTPException(status_code=400, detail="密码至少需要 6 个字符")
    user = store.create_user(payload.username, payload.password, payload.display_name)
    if user is None:
        raise HTTPException(status_code=409, detail="用户名已存在")
    return user


@app.get("/api/users", response_model=list[UserOut])
def list_users() -> list[UserOut]:
    return store.list_users()


@app.put("/api/users/{user_id}/role", response_model=UserOut)
def update_user_role(user_id: str, payload: UserRoleUpdate) -> UserOut:
    user = store.update_user_role(user_id, payload.role)
    if user is None:
        raise HTTPException(status_code=404, detail="用户不存在")
    return user


@app.get("/api/config", response_model=SystemConfigOut)
def get_config() -> SystemConfigOut:
    return config_store.read_public()


@app.put("/api/config", response_model=SystemConfigOut)
def save_config(config: SystemConfigIn) -> SystemConfigOut:
    return config_store.save(config)


@app.get("/api/config/check", response_model=ConfigCheckResponse)
def check_config() -> ConfigCheckResponse:
    configured = config_store.read_public().configured
    return ConfigCheckResponse(
        configured=configured,
        message="配置已完成" if configured else "请先在系统配置页面填写 DashScope API Key。",
    )


@app.post("/api/courses", response_model=CourseSummary)
def create_course(payload: CourseCreate) -> CourseSummary:
    if not payload.name.strip():
        raise HTTPException(status_code=400, detail="课程名称不能为空。")
    if not payload.assignment_name.strip():
        raise HTTPException(status_code=400, detail="作业名称不能为空。")
    if not payload.assignment_requirements.strip():
        raise HTTPException(status_code=400, detail="作业要求不能为空。")

    course = store.add_course(
        Course(
            name=payload.name.strip(),
            teacher_name=payload.teacher_name.strip(),
            teacher_user_id=payload.teacher_user_id,
            assignment_name=payload.assignment_name.strip(),
            assignment_requirements=payload.assignment_requirements.strip(),
        )
    )
    return _course_summary(course)


@app.get("/api/courses", response_model=list[CourseSummary])
def list_courses(teacher_user_id: str | None = Query(default=None)) -> list[CourseSummary]:
    courses = store.list_courses_by_teacher(teacher_user_id) if teacher_user_id else store.list_courses()
    return [_course_summary(course) for course in courses]


@app.get("/api/courses/{course_id}", response_model=CourseDetail)
def get_course(course_id: str) -> CourseDetail:
    course = store.get_course(course_id)
    if course is None:
        raise HTTPException(status_code=404, detail="课程不存在。")
    return CourseDetail(
        course=_course_summary(course),
        submissions=[_summary(session) for session in store.list_by_course(course_id)],
    )


def _compiler_demo_source() -> ReportSession:
    try:
        analysis_id = json.loads(DEMO_CONFIG.read_text(encoding="utf-8"))["compiler_analysis_id"]
    except (OSError, ValueError, KeyError, TypeError):
        raise HTTPException(503, "编译技术示例报告尚未配置。") from None
    source = store.get(analysis_id) if isinstance(analysis_id, str) else None
    if (not source or source.course_id != "COMP2026" or source.source_analysis_id or source.student_user_id
            or source.student_name != "编译原理 Demo · 演示学生" or source.status != "completed" or not source.result
            or source.result.get("_deletion_pending")):
        raise HTTPException(503, "编译技术示例报告尚未分析完成。")
    return source


@app.get("/api/demos/compiler")
def get_compiler_demo() -> dict[str, str]:
    source = _compiler_demo_source()
    return {"analysis_id": source.id, "filename": source.original_filename}


@app.websocket("/api/courses/{course_id}/wellbeing-demo/voice-qa")
async def wellbeing_voice_qa_websocket(websocket: WebSocket, course_id: str) -> None:
    await websocket.accept()
    course = store.get_course(course_id)
    if not course or course.assignment_spec.get("evaluation_mode") != WELLBEING_MODE:
        await websocket.send_json({"type": "error", "message": "此课程没有心理教育案例练习。"})
        await websocket.close()
        return
    try:
        config = config_store.require_private()
    except MissingConfigError:
        await websocket.send_json({"type": "error", "message": "请联系管理员配置语言模型后再试。"})
        await websocket.close()
        return
    await _run_voice_qa(websocket, course_id, config, wellbeing=WellbeingInterview(config))


@app.get("/api/courses/{course_id}/sessions", response_model=list[SessionSummary])
def list_course_sessions(course_id: str) -> list[SessionSummary]:
    if store.get_course(course_id) is None:
        raise HTTPException(status_code=404, detail="课程不存在。")
    return [_summary(session) for session in store.list_by_course(course_id)]


@app.post("/api/courses/{course_id}/sessions", response_model=AnalysisResponse)
async def create_course_session(
    course_id: str,
    background_tasks: BackgroundTasks,
    student_name: str = Form(...),
    student_user_id: str | None = Form(None),
    report_file: UploadFile | None = File(None),
    submission_files: list[UploadFile] = File(default=[]),
    stage_id: str = Form("all"),
) -> AnalysisResponse:
    course = store.get_course(course_id)
    if course is None:
        raise HTTPException(status_code=404, detail="课程不存在。")

    if course.assignment_spec.get("evaluation_mode") == WELLBEING_MODE:
        raise HTTPException(400, "本课程使用情景问答，请从课程页进入练习。")
    valid_stages = {s["id"] for s in course.assignment_spec.get("stages", [])}
    if is_compiler_progress(course.assignment_spec):
        valid_stages.update({"lab1", "lab2", "lab3", "design1", "design2", "design3", "design4"})
    if stage_id != "all" and stage_id not in valid_stages:
        raise HTTPException(status_code=400, detail="所选实验阶段不属于本课程。")
    if is_compiler_progress(course.assignment_spec):
        stage_id = "all"

    if student_user_id:
        store.enroll_course(course.id, student_user_id, student_name)

    return await _create_report_session(
        background_tasks=background_tasks,
        student_name=student_name,
        course_name=course.name,
        assignment_name=course.assignment_name,
        assignment_requirements=course.assignment_requirements,
        report_file=report_file,
        submission_files=submission_files,
        stage_id=stage_id,
        assignment_spec=course.assignment_spec,
        course_id=course.id,
        student_user_id=student_user_id,
    )


@app.post("/api/sessions", response_model=AnalysisResponse)
async def create_session(
    background_tasks: BackgroundTasks,
    student_name: str = Form(...),
    course_name: str = Form(...),
    assignment_name: str = Form(...),
    assignment_requirements: str = Form(""),
    student_user_id: str | None = Form(None),
    report_file: UploadFile | None = File(None),
    submission_files: list[UploadFile] = File(default=[]),
) -> AnalysisResponse:
    return await _create_report_session(
        background_tasks=background_tasks,
        student_name=student_name,
        course_name=course_name,
        assignment_name=assignment_name,
        assignment_requirements=assignment_requirements,
        report_file=report_file,
        submission_files=submission_files,
        student_user_id=student_user_id,
    )


async def _create_report_session(
    *,
    background_tasks: BackgroundTasks,
    student_name: str,
    course_name: str,
    assignment_name: str,
    assignment_requirements: str,
    report_file: UploadFile | None,
    submission_files: list[UploadFile] | None = None,
    stage_id: str = "all",
    assignment_spec: dict | None = None,
    course_id: str | None = None,
    student_user_id: str | None = None,
    student_number: str = "",
    batch_id: str | None = None,
    save_markdown: bool = False,
    queued: bool = False,
) -> AnalysisResponse:
    try:
        config_store.require_private()
    except MissingConfigError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    temp_session = ReportSession(
        course_id=course_id,
        student_user_id=student_user_id,
        student_name=student_name.strip(),
        student_number=student_number.strip(),
        batch_id=batch_id,
        save_markdown=save_markdown,
        course_name=course_name.strip(),
        assignment_name=assignment_name.strip(),
        assignment_requirements=assignment_requirements.strip(),
        original_filename="提交材料",
        stored_path=UPLOAD_DIR / "pending",
        stage_id=stage_id,
        assignment_spec=assignment_spec or {},
    )
    directory = UPLOAD_DIR / temp_session.id
    files = list(submission_files or []) + ([report_file] if report_file else [])
    try:
        manifest_path, manifest = await collect_submission(files, directory)
        temp_session.stored_path = manifest_path
        temp_session.submission_files = manifest
        names = [item["name"] for item in manifest if item["kind"] != "excluded"]
        temp_session.original_filename = (names[0] + (f" 等{len(names)}个文件" if len(names) > 1 else ""))[:255]
        session = store.add(temp_session)
    except Exception as exc:
        # Only this newly created UUID directory may be removed.
        if directory.resolve().parent == UPLOAD_DIR.resolve() and directory.exists():
            shutil.rmtree(directory)
        if isinstance(exc, SubmissionError):
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        raise
    background_tasks.add_task(_enqueue_analysis if queued else _analyze_in_background, session.id)
    return AnalysisResponse(session=_summary(session), result=None)


@app.get("/api/sessions", response_model=list[SessionSummary])
def list_sessions() -> list[SessionSummary]:
    return [_summary(session) for session in store.list()]


@app.get("/api/sessions/{session_id}/deletion-preview")
def preview_analysis_deletion(session_id: str) -> dict:
    try:
        return deletion_preview(store, session_id, UPLOAD_DIR)
    except DeletionError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.delete("/api/sessions/{session_id}")
def delete_saved_analysis(session_id: str) -> dict:
    try:
        return delete_analysis(store, session_id, UPLOAD_DIR)
    except DeletionError as exc:
        raise HTTPException(exc.status, str(exc)) from exc


@app.post("/api/courses/{course_id}/batch-analyses")
async def create_batch_analyses(
    course_id: str, background_tasks: BackgroundTasks,
    students: str = Form(...), submission_files: list[UploadFile] = File(...),
    save_markdown: bool = Form(False),
) -> dict:
    course = store.get_course(course_id)
    if not course:
        raise HTTPException(404, "课程不存在")
    if course.assignment_spec.get("evaluation_mode") == WELLBEING_MODE:
        raise HTTPException(400, "本课程使用情景问答，请从课程页进入练习。")
    try:
        entries = TypeAdapter(list[BatchStudentInput]).validate_json(students)
    except ValidationError as exc:
        raise HTTPException(400, "学生列表格式不正确，请为每位学生填写姓名并选择文件。") from exc
    if not 1 <= len(entries) <= 50 or len(submission_files) > 200:
        raise HTTPException(400, "每批支持 1–50 位学生、最多 200 个上传文件。")
    if sum(file.size or 0 for file in submission_files) > 200 * 1024 * 1024:
        raise HTTPException(400, "每批上传文件总计不能超过 200MB。")
    indices = [index for entry in entries for index in entry.file_indices]
    identities = [entry.student_number.strip() or entry.student_name.strip().casefold() for entry in entries]
    if any(not entry.student_name.strip() for entry in entries) or len(identities) != len(set(identities)):
        raise HTTPException(400, "学生姓名不能为空；同名学生请填写不同的学号，避免材料混淆。")
    if sorted(indices) != list(range(len(submission_files))):
        raise HTTPException(400, "每份文件必须且只能分配给一位学生。")
    try:
        config_store.require_private()
    except MissingConfigError as exc:
        raise HTTPException(409, str(exc)) from exc
    batch_id = uuid4().hex
    items = [dict(student_name=e.student_name.strip(), student_number=e.student_number.strip(), session_id=None, error=None) for e in entries]
    store.add_batch(batch_id, course_id, items)
    for index, entry in enumerate(entries):
        try:
            response = await _create_report_session(background_tasks=background_tasks,
                student_name=entry.student_name, student_number=entry.student_number, batch_id=batch_id,
                course_name=course.name, assignment_name=course.assignment_name,
                assignment_requirements=course.assignment_requirements, assignment_spec=course.assignment_spec,
                course_id=course_id, report_file=None,
                submission_files=[submission_files[i] for i in entry.file_indices], save_markdown=save_markdown, queued=True)
            items[index]["session_id"] = response.session.id
        except HTTPException as exc:
            items[index]["error"] = str(exc.detail)
        except Exception:
            logger.exception("Batch material collection failed for entry %d", index)
            items[index]["error"] = "材料接收失败，请单独重试该学生。"
        # Retain accepted entries and collection errors across refreshes/restarts.
        store.update_batch_items(batch_id, copy.deepcopy(items))
    return get_analysis_batch(batch_id)


@app.get("/api/analysis-batches/{batch_id}")
def get_analysis_batch(batch_id: str) -> dict:
    batch = store.get_batch(batch_id)
    if not batch:
        raise HTTPException(404, "批次不存在")
    items = []
    for item in batch["items"]:
        session = store.get(item["session_id"]) if item.get("session_id") else None
        items.append({**item, "session": _summary(session) if session else None})
    return {**batch, "items": items}


@app.post("/api/sessions/{session_id}/retry-analysis", response_model=AnalysisResponse)
def retry_analysis(session_id: str, background_tasks: BackgroundTasks) -> AnalysisResponse:
    with evaluation_access(store, session_id):
        return _retry_analysis(session_id, background_tasks)


def _retry_analysis(session_id: str, background_tasks: BackgroundTasks) -> AnalysisResponse:
    session = store.get(session_id)
    if not session:
        raise HTTPException(404, "分析不存在")
    if session.source_analysis_id or session.status != "failed":
        raise HTTPException(409, "只能重试失败的作业分析")
    store._update_status(session_id, type(session.status).pending, error=None)
    background_tasks.add_task(_enqueue_analysis, session_id)
    return AnalysisResponse(session=_summary(store.get(session_id)), result=None)


@app.get("/api/sessions/{session_id}/interviews", response_model=list[SessionSummary])
def list_interviews(session_id: str) -> list[SessionSummary]:
    session = store.get(session_id)
    if not session:
        raise HTTPException(404, "分析不存在")
    return [_summary(item) for item in store.list_interviews(session.source_analysis_id or session.id)]


@app.post("/api/sessions/{session_id}/interviews", response_model=AnalysisResponse)
def create_interview(session_id: str, payload: InterviewCreate) -> AnalysisResponse:
    with evaluation_access(store, session_id):
        return _create_interview(session_id, payload)


def _create_interview(session_id: str, payload: InterviewCreate) -> AnalysisResponse:
    source = store.get(session_id)
    if source and source.source_analysis_id:
        source = store.get(source.source_analysis_id)
    if not source:
        raise HTTPException(404, "分析不存在")
    if source.status != "completed" or not source.result:
        raise HTTPException(409, "作业分析完成后才能开始独立问答")
    if payload.scripted_demo:
        if source.id != _compiler_demo_source().id:
            raise HTTPException(404, "此分析没有配置演示脚本。")
        snapshot = analysis_snapshot(source.result)
        question = next((q for q in snapshot.get("question_plan", [])
                         if q.get("stage_id") == "phase1" and q.get("task_id") == "p1-lexer"), None)
        if question is None:
            raise HTTPException(409, "示例报告缺少阶段一的作业证据。")
        question = dict(question, question=COMPILER_DEMO_QUESTION, question_type="open", options=[],
                        correct_option=None, guidance_choices=[], follow_up_when_insufficient=[],
                        learning_goal="先读全标识符，再用完整单词查关键字表")
        question.pop("reflection_follow_up", None)
        snapshot["question_plan"] = [question]
        policy = snapshot["interview_policy"]
        policy.pop("classroom_check", None)
        policy.update(min_dialogue_rounds=0, max_dialogue_rounds=0)
        snapshot["scripted_demo"] = True
    else:
        prepared = refine_report_plan(source.result, config_store.read_private())
        if prepared is not source.result:
            source = store.update_result(source.id, prepared) or source
            _save_markdown_if_enabled(source.id)
        snapshot = analysis_snapshot(source.result)
    interview = ReportSession(course_id=source.course_id, student_user_id=source.student_user_id,
        student_name=source.student_name, student_number=source.student_number, batch_id=source.batch_id,
        source_analysis_id=source.id, save_markdown=source.save_markdown if payload.save_markdown is None else payload.save_markdown,
        round_state="ready", course_name=source.course_name, assignment_name=source.assignment_name,
        assignment_requirements=source.assignment_requirements, original_filename=source.original_filename,
        stored_path=source.stored_path, stage_id=source.stage_id, submission_files=copy.deepcopy(source.submission_files),
        assignment_spec=copy.deepcopy(source.assignment_spec), status="completed",
        result=snapshot)
    store.add(interview)
    _save_markdown_if_enabled(interview.id)
    return AnalysisResponse(session=_summary(store.get(interview.id)), result=interview.result)


@app.put("/api/sessions/{session_id}/archive-preference", response_model=SessionSummary)
def set_archive_preference(session_id: str, payload: ArchivePreference) -> SessionSummary:
    with evaluation_access(store, session_id):
        return _set_archive_preference(session_id, payload)


def _set_archive_preference(session_id: str, payload: ArchivePreference) -> SessionSummary:
    if not store.get(session_id):
        raise HTTPException(404, "评价不存在")
    store.patch_evaluation(session_id, save_markdown=payload.enabled)
    _save_markdown_if_enabled(session_id)
    return _summary(store.get(session_id))


@app.post("/api/sessions/{session_id}/markdown", response_model=SessionSummary)
def save_evaluation_markdown(session_id: str) -> SessionSummary:
    return set_archive_preference(session_id, ArchivePreference(enabled=True))


@app.get("/api/sessions/{session_id}/markdown")
def download_evaluation_markdown(session_id: str) -> FileResponse:
    with evaluation_access(store, session_id):
        return _download_evaluation_markdown(session_id)


def _download_evaluation_markdown(session_id: str) -> FileResponse:
    session = store.get(session_id)
    if not session:
        raise HTTPException(404, "评价不存在")
    path = archive_path(session)
    if not path.is_file():
        raise HTTPException(404, "尚未保存 Markdown，请先点击保存。")
    return FileResponse(path, media_type="text/markdown; charset=utf-8", filename=path.name)


@app.get("/api/sessions/{session_id}", response_model=AnalysisResponse)
def get_session(session_id: str) -> AnalysisResponse:
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    source = store.get(session.source_analysis_id) if session.source_analysis_id else session
    if source is None or (source.result or {}).get("_deletion_pending"):
        raise HTTPException(409, "该分析正在删除，请返回分析库完成删除。")
    return AnalysisResponse(session=_summary(session), result=session.result)


@app.get("/api/sessions/{session_id}/qa-records", response_model=list[QARecord])
def list_qa_records(session_id: str) -> list[QARecord]:
    if store.get(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    return store.list_qa_records(session_id)


@app.post("/api/sessions/{session_id}/qa-records", response_model=QARecord)
def create_qa_record(session_id: str, payload: QARecordCreate) -> QARecord:
    with evaluation_access(store, session_id):
        return _create_qa_record(session_id, payload)


def _create_qa_record(session_id: str, payload: QARecordCreate) -> QARecord:
    if store.get(session_id) is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if not payload.question.strip() or not payload.answer.strip():
        raise HTTPException(status_code=400, detail="问题和回答不能为空。")
    return store.add_qa_record(
        report_id=session_id,
        question=payload.question,
        answer=payload.answer,
        user_id=payload.created_by_user_id,
    )


@app.post("/api/courses/{course_id}/enroll", response_model=CourseSummary)
def enroll_course(course_id: str, payload: CourseJoinRequest) -> CourseSummary:
    if not payload.student_user_id.strip():
        raise HTTPException(status_code=400, detail="缺少学生用户 ID")
    course = store.enroll_course(
        course_id=course_id.strip(),
        student_user_id=payload.student_user_id.strip(),
        student_name=payload.student_name.strip(),
    )
    if course is None:
        raise HTTPException(status_code=404, detail="课程码不存在")
    return _course_summary(course)


@app.get("/api/students/{student_user_id}/courses", response_model=list[StudentCourse])
def list_student_courses(student_user_id: str) -> list[StudentCourse]:
    courses = store.list_enrolled_courses(student_user_id)
    return [
        StudentCourse(
            course=_course_summary(course),
            latest_submission=(
                _summary(session)
                if (session := store.latest_for_student_course(student_user_id, course.id)) is not None
                else None
            ),
            submissions=[_summary(s) for s in store.list_student_submissions(student_user_id, course.id)],
        )
        for course in courses
    ]


@app.websocket("/api/sessions/{session_id}/voice-qa")
async def voice_qa_websocket(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()
    session = store.get(session_id)
    if session is None:
        await websocket.send_json({"type": "error", "message": "会话不存在"})
        await websocket.close()
        return
    if session.status != "completed" or not session.result:
        await websocket.send_json({"type": "error", "message": "请先等待报告分析完成"})
        await websocket.close()
        return
    await _run_voice_qa(websocket, session_id, config_store.read_private(), session=session)


async def _run_voice_qa(
    websocket: WebSocket, session_id: str, config: SystemConfigIn, *,
    session: ReportSession | None = None, wellbeing: WellbeingInterview | None = None,
) -> None:
    independent = bool(getattr(session, "source_analysis_id", None))

    result = with_classroom_question(session.result) if session is not None else {}
    question_plan = result.get("question_plan") or []
    previous_assessment = result.get("final_assessment") or {}
    policy_version = result.get("interview_policy", {}).get("plan_version", 0)
    guided_policy = policy_version >= 3
    adaptive_policy = policy_version >= 4
    if previous_assessment.get("status") == "insufficient_qa" and not guided_policy:
        remaining = set(previous_assessment.get("missing_required_questions") or [])
        question_plan = [q for q in question_plan if q.get("id") in remaining]
    transcript = DialogTranscript()
    budget = InterviewBudget()
    planned = PlannedInterview(question_plan) if result.get("grading_policy", {}).get("version") == 2 and question_plan else None
    coach = DialogueCoach(config) if adaptive_policy and planned else None
    if coach:
        planned = ConversationalInterview(question_plan, coach, result)
    driver = wellbeing or planned
    system_prompt = build_realtime_system_prompt(
        str(result.get("voice_qa_prompt") or ""), question_plan, controlled=driver is not None)
    if planned:
        budget.max_questions = len(planned.plan) * 4
    round_id = session_id if independent else uuid4().hex
    round_started_at = datetime.now().isoformat()
    relay_audio = driver is None
    pending_prompt = ""
    controlled_ended = False
    relay_reply_id = ""
    client = RealtimeDialogClient(system_prompt=system_prompt, config=config)
    stop_event = asyncio.Event()
    voice_started = time.monotonic()
    audio_chunks = audio_bytes = interruptions = 0
    last_audio_at = max_audio_gap = 0.0
    voice_messages: list[dict] = []
    voice_finished = False
    voice_claimed = False

    async def send_text(payload: dict) -> None:
        if independent:
            voice_messages.append(dict(role="teacher" if payload["type"] == "model_text" else "student",
                                       text=payload["text"], created_at=datetime.now().isoformat()))
            await asyncio.to_thread(store.patch_evaluation, session_id, {"voice_transcript": list(voice_messages)})
        await websocket.send_json(payload)

    records_saved = False
    saved_records: list[dict] = []

    def persist_records() -> list[dict]:
        nonlocal records_saved, saved_records
        if session is None:
            return []
        if records_saved:
            return saved_records
        records = transcript.records()
        record_ids = []
        interview_evidence = []
        for record in records:
            if record["question"].strip() and record["answer"].strip():
                saved = store.add_qa_record(
                    report_id=session_id,
                    question=record["question"],
                    answer=record["answer"],
                    user_id=session.student_user_id,
                )
                if guided_policy and planned and isinstance(getattr(saved, "id", None), str):
                    index = len(record_ids)
                    record_ids.append(saved.id)
                    if index < len(planned.answer_events):
                        interview_evidence.append(dict(planned.answer_events[index], record_id=saved.id,
                                                       round_id=round_id, plan_version=policy_version))
        if guided_policy and planned:
            updated_result = dict(result)
            previous_round = result.get("voice_interview") or {}
            if previous_round.get("record_ids"):
                updated_result["voice_interview_history"] = list(result.get("voice_interview_history", [])) + [
                    dict(previous_round, interview_evidence=result.get("interview_evidence", []))]
            updated_result["voice_interview"] = dict(planned.progress(), round_id=round_id,
                started_at=round_started_at, ended_at=datetime.now().isoformat(), plan_version=policy_version,
                record_ids=record_ids, limit_reached=False)
            if adaptive_policy:
                updated_result["voice_interview"]["teaching_feedback"] = planned.feedback_events
            updated_result["interview_evidence"] = interview_evidence
            if independent:
                updated_result["voice_transcript"] = voice_messages
                # The error handler and live transcript writer may have already
                # patched this row. A stale full snapshot would erase their data.
                patch_keys = ["voice_interview", "interview_evidence", "voice_transcript"]
                if previous_round.get("record_ids"):
                    patch_keys.append("voice_interview_history")
                store.patch_evaluation(session_id, {key: updated_result[key] for key in patch_keys})
            else:
                store.update_result(session_id, updated_result)
        records_saved = True
        saved_records = records
        return records

    try:
        if isinstance(session, ReportSession):
            with evaluation_access(store, session_id):
                if independent:
                    if not store.claim_interview(session_id):
                        raise RealtimeConfigError("该轮已使用，请新建一轮独立问答。")
                else:
                    store.patch_evaluation(session_id, round_state="running")
                voice_claimed = True
                if result is not session.result:
                    store.patch_evaluation(session_id, {key: result[key] for key in ("question_plan", "classroom_check")})
        await client.connect()
        await websocket.send_json(
            {
                "type": "ready",
                "sample_rate": 24000,
                "sample_format": "float32",
                "message": "实时语音问答已连接",
                "connection_ms": getattr(client, "connection_ms", 0),
            }
        )
        if driver:
            intro = ("你好，先聊一道课堂上的小问题，再聊聊你的作业。" if policy_version >= 10 else
                              "你好，我们围绕你报告里的设计、亮点和待改进之处聊一聊，也请说说你亲自验证过什么。"
                              if policy_version >= 6 else "你好，我们结合你当前提交的编译器，按阶段聊一聊处理思路。")
            if result.get("scripted_demo"):
                intro = "你好，我们来聊聊你在报告里演示的词法分析。"
            pending_prompt = ("" if wellbeing else intro) + driver.start()
            budget.questions_asked = driver.questions_asked
            transcript.turns.append(DialogTurn(question=pending_prompt, answer=""))
            await send_text({"type": "model_text", "text": pending_prompt, "ended": False})
            await client.say_hello(pending_prompt)
            await websocket.send_json({"type": "interview_progress", **driver.progress()})
        else:
            await client.chat_text_query("请按照系统提示词开始本次课程报告语音问答，只说一句简短开场，然后提出第一个问题。")

        async def browser_to_dialog() -> None:
            while not stop_event.is_set():
                message = await websocket.receive()
                if message.get("type") == "websocket.disconnect":
                    raise WebSocketDisconnect(code=message.get("code", 1000))
                if stop_event.is_set():
                    break
                if message.get("bytes") is not None:
                    await client.send_audio(message["bytes"])
                elif message.get("text"):
                    payload = json.loads(message["text"])
                    if payload.get("type") == "finish":
                        stop_event.set()
                        break

        async def dialog_to_browser() -> None:
            nonlocal audio_chunks, audio_bytes, interruptions, last_audio_at, max_audio_gap
            nonlocal relay_audio, pending_prompt, controlled_ended, relay_reply_id
            while not stop_event.is_set():
                response = await client.receive()
                message_type = response.get("message_type")
                payload_msg = response.get("payload_msg")
                if message_type == "SERVER_ACK" and isinstance(payload_msg, bytes):
                    if not relay_audio:
                        continue
                    now = time.monotonic()
                    if last_audio_at:
                        max_audio_gap = max(max_audio_gap, now - last_audio_at)
                    last_audio_at = now
                    audio_chunks += 1
                    audio_bytes += len(payload_msg)
                    await websocket.send_bytes(payload_msg)
                    continue
                if message_type == "SERVER_ERROR":
                    raise RealtimeConfigError(provider_error_message(response))
                if message_type != "SERVER_FULL_RESPONSE":
                    continue

                event = response.get("event")
                if driver:
                    if event == 350:
                        # The provider may also generate a free-form response.
                        # Only our explicit TTS text is sent to the browser.
                        relay_audio = isinstance(payload_msg, dict) and payload_msg.get("tts_type") == "chat_tts_text"
                        if relay_audio:
                            relay_reply_id = payload_msg.get("reply_id", "")
                            last_audio_at = 0.0
                            await websocket.send_json({"type": "audio_start"})
                    elif event == 359 and relay_audio and (not relay_reply_id or
                            isinstance(payload_msg, dict) and payload_msg.get("reply_id") == relay_reply_id):
                        await websocket.send_json({"type": "audio_end"})
                        if controlled_ended:
                            stop_event.set()
                            break
                        await websocket.send_json({"type": "interview_progress", **driver.progress()})
                        relay_audio = False
                    elif event == 450 and not controlled_ended:
                        interruptions += 1
                        relay_audio = False
                        await websocket.send_json({"type": "interrupted"})
                    elif event in {451, 452, 453, 459} and not controlled_ended:
                        transcript.absorb_text(event, payload_msg)
                        if event == 459 and is_thinking_pause(transcript.current_user_text):
                            # A request for thinking time is part of the raw
                            # conversation, not an answer or a reason to advance.
                            text = transcript.current_user_text.strip()
                            transcript.current_user_text = ""
                            await send_text({"type": "user_text", "text": text})
                            await websocket.send_json({"type": "listening", "message": "正在等待你继续回答，可以慢慢想"})
                            continue
                        user_text = transcript.finalize_event(event)
                        if user_text:
                            await send_text(user_text)
                            if wellbeing:
                                await websocket.send_json({"type": "thinking", "message": "正在根据你的回答继续交流"})
                                next_question = await wellbeing.answer_interactively(user_text["text"])
                            elif adaptive_policy:
                                if not planned.reflection_active:
                                    await websocket.send_json({"type": "thinking", "message": "正在结合你的回答继续交流"})
                                next_question = await planned.answer_interactively(user_text["text"])
                            else:
                                next_question = planned.answer(user_text["text"])
                            await websocket.send_json({"type": "interview_progress", **driver.progress()})
                            budget.questions_asked = driver.questions_asked
                            controlled_ended = next_question is None
                            pending_prompt = next_question or (
                                wellbeing.closing_feedback if wellbeing else getattr(planned, "closing_feedback", "") + DIALOG_DONE_PHRASE
                            )
                            if next_question:
                                transcript.turns.append(DialogTurn(question=next_question, answer=""))
                            await send_text({"type": "model_text", "text": pending_prompt, "ended": controlled_ended})
                            await client.speak_text(pending_prompt)
                    elif event == 599:
                        raise RealtimeConfigError("语音控制服务返回错误，请检查后端日志并重新开始。")
                    continue
                if event == 350:
                    last_audio_at = 0.0
                    await websocket.send_json({"type": "audio_start"})
                elif event == 359:
                    await websocket.send_json({"type": "audio_end"})
                elif event == 450:
                    interruptions += 1
                    await websocket.send_json({"type": "interrupted"})

                transcript.absorb_text(event, payload_msg)
                final_text = transcript.finalize_event(event)
                if final_text:
                    await send_text(final_text)
                    if final_text["type"] == "model_text" and not final_text.get("ended"):
                        budget.record_question()
                        await websocket.send_json({"type": "interview_progress", "questions_asked": budget.questions_asked,
                                                   "max_questions": budget.max_questions})
                    if final_text["type"] == "user_text" and budget.reached:
                        # Keep the tenth answer, then stop before the provider
                        # can start another automatic response.
                        stop_event.set()
                        break
                    if final_text.get("ended"):
                        stop_event.set()
                        try:
                            await client.finish_session()
                        except Exception:
                            pass
                        break

        tasks = [
            asyncio.create_task(browser_to_dialog()),
            asyncio.create_task(dialog_to_browser()),
        ]
        # Either a normal finish or an unexpected disconnect must release both
        # directions; waiting only for stop_event leaked failed voice sessions.
        _, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        stop_event.set()
        for task in pending:
            task.cancel()
        outcomes = await asyncio.gather(*tasks, return_exceptions=True)

        records = persist_records()
        for outcome in outcomes:
            if isinstance(outcome, Exception):
                raise outcome
        if result.get("grading_policy", {}).get("version") == 2 and not guided_policy:
            store.update_result(session_id, dict(result, voice_interview=dict(
                questions_asked=budget.questions_asked, max_questions=budget.max_questions, limit_reached=budget.reached)))
        voice_finished = True
        if isinstance(session, ReportSession):
            store.patch_evaluation(session_id, round_state="finished")
        if wellbeing:
            reason = "planned_complete" if controlled_ended else "user_stopped"
        elif planned:
            reason = "planned_complete" if planned.index >= len(planned.plan) else "user_stopped"
        else:
            reason = "question_limit" if budget.reached else "finished"
        done = {"type": "done", "records": records, "reason": reason}
        if wellbeing and controlled_ended and wellbeing.report:
            done["wellbeing_report"] = wellbeing.report
        await websocket.send_json(done)
    except (RealtimeConfigError, EvaluationUnavailable) as exc:
        if independent and voice_claimed:
            store.patch_evaluation(session_id, {"_voice_error": str(exc)})
        await websocket.send_json({"type": "error", "message": str(exc)})
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("Voice dialog failed for session %s", session_id)
        if independent and voice_claimed:
            store.patch_evaluation(session_id, {"_voice_error": realtime_error_message(exc)})
        await websocket.send_json({"type": "error", "message": realtime_error_message(exc)})
    finally:
        if independent and voice_claimed:
            try:
                # Persist before any await: ASGI cancellation can otherwise skip paired evidence.
                persist_records()
                store.patch_evaluation(session_id, {"voice_transcript": voice_messages},
                                       round_state="finished" if voice_finished else "interrupted")
                _save_markdown_if_enabled(session_id)
            except Exception:
                logger.exception("Could not finish interview archive %s", session_id)
        elif isinstance(session, ReportSession) and voice_claimed:
            store.patch_evaluation(session_id, round_state="finished" if voice_finished else "interrupted")
        logging.getLogger("uvicorn.error.voice").info("Voice stream session=%s connect_ms=%s elapsed_s=%.2f chunks=%d audio_s=%.2f max_packet_gap_ms=%.1f interruptions=%d",
                    session_id, getattr(client, "connection_ms", 0), time.monotonic() - voice_started,
                    audio_chunks, audio_bytes / 4 / 24000, max_audio_gap * 1000, interruptions)
        try:
            await client.finish_session()
            await client.finish_connection()
        except Exception:
            pass
        await client.close()
        if coach:
            await coach.close()
        try:
            await websocket.close()
        except Exception:
            pass


@app.post("/api/sessions/{session_id}/voice-qa-summary", response_model=VoiceQASummaryResponse)
def create_voice_qa_summary(session_id: str) -> VoiceQASummaryResponse:
    with evaluation_access(store, session_id) as session:
        if session.round_state == "running":
            raise HTTPException(409, "请结束语音问答后再生成总结")
        previous_state = session.round_state
        store.patch_evaluation(session_id, round_state="summarizing")
        try:
            response = _create_voice_qa_summary(session_id)
        finally:
            store.patch_evaluation(session_id, round_state=previous_state)
            _save_markdown_if_enabled(session_id)
        response.session.round_state = previous_state
        return response


def _create_voice_qa_summary(session_id: str) -> VoiceQASummaryResponse:
    session = store.get(session_id)
    if session is None:
        raise HTTPException(status_code=404, detail="会话不存在")
    if session.status != "completed" or not session.result:
        raise HTTPException(status_code=409, detail="请先等待报告分析完成")

    qa_records = store.list_qa_records(session_id)
    guided_policy = session.result.get("interview_policy", {}).get("plan_version", 0) >= 3
    if guided_policy:
        interview = session.result.get("voice_interview") or {}
        if interview.get("plan_version") != session.result.get("interview_policy", {}).get("plan_version"):
            raise HTTPException(status_code=409, detail="题单已更新，请先开始本轮语音问答，再生成总结。")
        record_ids = set(interview.get("record_ids") or [])
        qa_records = [record for record in qa_records if record.id in record_ids]
    if not qa_records:
        raise HTTPException(status_code=409, detail="还没有可总结的问答记录")

    try:
        config = config_store.require_private()
    except MissingConfigError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    try:
        assessment = summarize_voice_qa(
            file_path=session.stored_path,
            student_name=session.student_name,
            course_name=session.course_name,
            assignment_name=session.assignment_name,
            assignment_requirements=session.assignment_requirements,
            report_analysis=session.result,
            qa_records=[record.model_dump(mode="json") for record in qa_records],
            config=config,
        )
    except Exception as exc:
        if session.source_analysis_id:
            store.patch_evaluation(session_id, {"_voice_error": f"总结评分失败：{exc}"})
            _save_markdown_if_enabled(session_id)
        raise HTTPException(status_code=502, detail=f"问答评分生成失败：{exc}") from exc
    summary = assessment["summary"]
    next_result = dict(session.result or {})
    if guided_policy:
        assessment["interview_plan_version"] = session.result["interview_policy"]["plan_version"]
        previous = next_result.get("final_assessment")
        history = list(next_result.get("previous_interviews", []))
        if previous and not any(item.get("final_assessment") == previous for item in history):
            history.append(dict(final_assessment=previous, voice_qa_summary=next_result.get("voice_qa_summary", "")))
        next_result["previous_interviews"] = history
        next_result["interview_policy_updated"] = False
    next_result["voice_qa_summary"] = summary
    next_result["final_assessment"] = assessment
    next_result.pop("_voice_error", None)
    updated = store.update_result(session_id, next_result) or session
    _save_markdown_if_enabled(session_id)
    updated = store.get(session_id) or updated
    return VoiceQASummaryResponse(
        session=_summary(updated),
        qa_records=qa_records,
        summary=summary,
        assessment=assessment,
    )
