from __future__ import annotations

from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from backend.app.database import (
    CourseEnrollmentRow,
    AnalysisBatchRow,
    CourseRow,
    QARecordRow,
    ReportRow,
    SessionLocal,
    UserRow,
    count_reports_for_course,
    hash_password,
)
from backend.app.models import AnalysisStatus, Course, QARecord, ReportSession, UserOut, UserRole
from backend.app.services.evaluation_lifecycle import EvaluationUnavailable


def _ordered_reports(db: Session, *filters, limit: int | None = None) -> list[ReportRow]:
    """Sort only narrow IDs: sorting full JSON results can exhaust MySQL's sort buffer."""
    query = select(ReportRow.id).where(*filters).order_by(ReportRow.created_at.desc(), ReportRow.id.desc())
    if limit is not None:
        query = query.limit(limit)
    ids = db.scalars(query).all()
    if not ids:
        return []
    rows = {row.id: row for row in db.scalars(select(ReportRow).where(ReportRow.id.in_(ids)))}
    return [rows[report_id] for report_id in ids if report_id in rows]


class MySQLStore:
    def replace_for_student_course(self, session: ReportSession) -> ReportSession:
        """Compatibility entry point: retain every submission and its defense history."""
        return self.add(session)

    def add(self, session: ReportSession) -> ReportSession:
        with SessionLocal() as db:
            if session.source_analysis_id:
                source = db.scalar(select(ReportRow).where(ReportRow.id == session.source_analysis_id).with_for_update())
                if source is None or (source.result or {}).get("_deletion_pending"):
                    raise EvaluationUnavailable("原作业分析已删除或正在删除")
                policy = (session.result or {}).get("interview_policy", {})
                if session.course_id and policy.get("plan_version", 0) >= 10 and policy.get("classroom_check", {}).get("bank_id") == "compiler-classroom":
                    from backend.app.services.classroom_bank import with_classroom_question
                    # Serialize course-wide draws across students and workers.
                    # Selection and saving share a transaction: a failed insert
                    # never consumes a draw, and a restart retains the history.
                    db.scalar(select(CourseRow).where(CourseRow.id == session.course_id).with_for_update())
                    qid = ReportRow.result["classroom_check"]["question_id"].as_string()
                    sequence = ReportRow.result["classroom_check"]["draw_sequence"].as_integer()
                    draws = db.execute(select(qid, sequence, ReportRow.created_at, ReportRow.id).where(
                        ReportRow.course_id == session.course_id, qid.is_not(None))).all()
                    # Even ORDER BY a scalar JSON expression can make MySQL
                    # retain the source JSON in its sort buffer. Sort the small
                    # projected history in Python instead.
                    draws = sorted(draws, key=lambda item: (item[2], item[3]))
                    # MySQL timestamps may have only second precision. A
                    # persisted sequence keeps concurrent/same-second draws in
                    # their actual order across cycle boundaries and restarts.
                    legacy = [qid for qid, seq, _, _ in draws if not isinstance(seq, int) or seq < 1]
                    numbered = sorted((seq, qid) for qid, seq, _, _ in draws if isinstance(seq, int) and seq > 0)
                    history = [*legacy, *(qid for _, qid in numbered)]
                    session.result = with_classroom_question(session.result, previous_question_ids=history)
                    draw_number = (numbered[-1][0] if numbered else 0) + 1
                    session.result["classroom_check"]["draw_sequence"] = draw_number
                    last = session.result["question_plan"][-1]
                    if last.get("reflection_follow_up"):
                        from backend.app.services.report_interview import REFLECTION_QUESTIONS
                        last["reflection_follow_up"] = REFLECTION_QUESTIONS[(draw_number - 1) % len(REFLECTION_QUESTIONS)]
            db.add(
                ReportRow(
                    id=session.id,
                    course_id=session.course_id,
                    student_user_id=session.student_user_id,
                    student_name=session.student_name,
                    student_number=session.student_number,
                    batch_id=session.batch_id,
                    source_analysis_id=session.source_analysis_id,
                    save_markdown=session.save_markdown,
                    round_state=session.round_state,
                    course_name=session.course_name,
                    assignment_name=session.assignment_name,
                    assignment_requirements=session.assignment_requirements,
                    original_filename=session.original_filename,
                    stored_path=str(session.stored_path),
                    stage_id=session.stage_id,
                    submission_files=session.submission_files,
                    assignment_spec=session.assignment_spec,
                    created_at=session.created_at,
                    status=session.status,
                    result=session.result,
                    error=session.error,
                )
            )
            db.commit()
        return session

    def get(self, session_id: str) -> ReportSession | None:
        with SessionLocal() as db:
            row = db.get(ReportRow, session_id)
            return _report_from_row(row) if row else None

    def list(self) -> list[ReportSession]:
        with SessionLocal() as db:
            rows = _ordered_reports(db, ReportRow.source_analysis_id.is_(None))
            return [_report_from_row(row) for row in rows]

    def list_by_course(self, course_id: str) -> list[ReportSession]:
        with SessionLocal() as db:
            rows = _ordered_reports(db, ReportRow.course_id == course_id, ReportRow.source_analysis_id.is_(None))
            return [_report_from_row(row) for row in _latest_rows_by_student(rows)]

    def latest_for_student_course(self, student_user_id: str, course_id: str) -> ReportSession | None:
        with SessionLocal() as db:
            rows = _ordered_reports(db, ReportRow.course_id == course_id,
                                    ReportRow.student_user_id == student_user_id, ReportRow.source_analysis_id.is_(None), limit=1)
            row = rows[0] if rows else None
            return _report_from_row(row) if row else None

    def list_student_submissions(self, student_user_id: str, course_id: str) -> list[ReportSession]:
        with SessionLocal() as db:
            rows = _ordered_reports(db, ReportRow.course_id == course_id,
                                    ReportRow.student_user_id == student_user_id, ReportRow.source_analysis_id.is_(None))
            return [_report_from_row(row) for row in rows]

    def mark_processing(self, session_id: str) -> None:
        self._update_status(session_id, AnalysisStatus.processing, error=None)

    def list_interviews(self, source_id: str) -> list[ReportSession]:
        with SessionLocal() as db:
            return [_report_from_row(row) for row in _ordered_reports(db, ReportRow.source_analysis_id == source_id)]

    def claim_interview(self, session_id: str) -> bool:
        with SessionLocal() as db:
            interview = db.get(ReportRow, session_id)
            if not interview:
                return False
            source = db.scalar(select(ReportRow).where(ReportRow.id == (interview.source_analysis_id or session_id)).with_for_update())
            if source is None or (source.result or {}).get("_deletion_pending"):
                return False
            changed = db.execute(update(ReportRow).where(ReportRow.id == session_id, ReportRow.round_state == "ready")
                                 .values(round_state="running"))
            db.commit()
            return changed.rowcount == 1

    def patch_evaluation(self, session_id: str, result_patch: dict | None = None, **fields) -> ReportSession | None:
        with SessionLocal() as db:
            row = db.scalar(select(ReportRow).where(ReportRow.id == session_id).with_for_update())
            if row is None:
                return None
            if result_patch is not None:
                row.result = {**(row.result or {}), **result_patch}
            for name, value in fields.items():
                if name not in {"save_markdown", "round_state"}:
                    raise ValueError("Unsupported evaluation field")
                setattr(row, name, value)
            db.commit()
            return _report_from_row(row)

    def add_batch(self, batch_id: str, course_id: str, items: list[dict]) -> None:
        with SessionLocal() as db:
            db.add(AnalysisBatchRow(id=batch_id, course_id=course_id, items=items))
            db.commit()

    def update_batch_items(self, batch_id: str, items: list[dict]) -> None:
        with SessionLocal() as db:
            row = db.get(AnalysisBatchRow, batch_id)
            if row is None:
                return
            ids = [item["session_id"] for item in items if item.get("session_id")]
            existing = set(db.scalars(select(ReportRow.id).where(ReportRow.id.in_(ids)))) if ids else set()
            row.items = [item for item in items if not item.get("session_id") or item["session_id"] in existing]
            db.commit()

    def count_family_qa(self, ids: list[str]) -> int:
        with SessionLocal() as db:
            return db.scalar(select(func.count(QARecordRow.id)).where(QARecordRow.report_id.in_(ids))) or 0

    def has_external_material_references(self, ids: list[str], paths: list[Path]) -> bool:
        with SessionLocal() as db:
            for stored, files, markdown_path in db.execute(select(ReportRow.stored_path, ReportRow.submission_files,
                        ReportRow.result["_markdown_export"]["path"].as_string()).where(ReportRow.id.not_in(ids))):
                references = [stored, *((item.get("stored_path")) for item in files or [])]
                references.append(markdown_path)
                for value in filter(None, references):
                    referenced = Path(value).resolve()
                    if any(referenced == path.resolve() or referenced.is_relative_to(path.resolve()) for path in paths):
                        return True
        return False

    def prepare_analysis_deletion(self, session_id: str) -> None:
        with SessionLocal() as db:
            row = db.scalar(select(ReportRow).where(ReportRow.id == session_id).with_for_update())
            if row is None:
                raise EvaluationUnavailable("分析已删除")
            busy = db.scalar(select(ReportRow.id).where(
                (ReportRow.id == session_id) | (ReportRow.source_analysis_id == session_id),
                ReportRow.round_state.in_(["running", "summarizing"])).limit(1))
            if busy:
                raise EvaluationUnavailable("正在问答或生成评分，请结束后再删除")
            row.result = {**(row.result or {}), "_deletion_pending": True}
            db.commit()

    def finish_analysis_deletion(self, session_id: str) -> None:
        with SessionLocal() as db:
            source = db.scalar(select(ReportRow).where(ReportRow.id == session_id).with_for_update())
            if source is None:
                return
            if not (source.result or {}).get("_deletion_pending"):
                raise ValueError("分析尚未准备删除")
            ids = list(db.scalars(select(ReportRow.id).where(
                (ReportRow.id == session_id) | (ReportRow.source_analysis_id == session_id))))
            db.execute(delete(QARecordRow).where(QARecordRow.report_id.in_(ids)))
            db.execute(delete(ReportRow).where(ReportRow.id.in_(ids)))
            for batch in db.scalars(select(AnalysisBatchRow).with_for_update()):
                remaining = [item for item in batch.items if item.get("session_id") not in ids]
                if len(remaining) != len(batch.items):
                    if remaining:
                        batch.items = remaining
                    else:
                        db.delete(batch)
            db.commit()

    def get_batch(self, batch_id: str) -> dict | None:
        with SessionLocal() as db:
            row = db.get(AnalysisBatchRow, batch_id)
            return dict(id=row.id, course_id=row.course_id, created_at=row.created_at, items=row.items) if row else None

    def recover_evaluations(self) -> list[str]:
        with SessionLocal() as db:
            db.execute(update(ReportRow).where(ReportRow.round_state.in_(["running", "summarizing"])).values(round_state="interrupted"))
            ids = list(db.scalars(select(ReportRow.id).where(ReportRow.source_analysis_id.is_(None),
                                  ReportRow.status.in_([AnalysisStatus.pending, AnalysisStatus.processing]))))
            db.commit()
            return ids

    def mark_completed(self, session_id: str, result: dict) -> None:
        self._update_status(session_id, AnalysisStatus.completed, result=result, error=None)

    def mark_failed(self, session_id: str, error: str) -> None:
        self._update_status(session_id, AnalysisStatus.failed, error=error)

    def update_analysis_progress(self, session_id: str, progress: dict) -> None:
        with SessionLocal() as db:
            row = db.get(ReportRow, session_id)
            if row is None or row.status != AnalysisStatus.processing:
                return
            row.result = {**(row.result or {}), "_analysis_progress": progress}
            db.commit()

    def update_result(self, session_id: str, result: dict) -> ReportSession | None:
        with SessionLocal() as db:
            row = db.get(ReportRow, session_id)
            if row is None:
                return None
            row.result = result
            db.commit()
            db.refresh(row)
            return _report_from_row(row)

    def add_course(self, course: Course) -> Course:
        with SessionLocal() as db:
            db.add(
                CourseRow(
                    id=course.id,
                    name=course.name,
                    teacher_name=course.teacher_name,
                    teacher_user_id=course.teacher_user_id,
                    assignment_name=course.assignment_name,
                    assignment_requirements=course.assignment_requirements,
                    assignment_spec=course.assignment_spec,
                    created_at=course.created_at,
                )
            )
            db.commit()
        return course

    def get_course(self, course_id: str) -> Course | None:
        with SessionLocal() as db:
            row = db.get(CourseRow, course_id)
            return _course_from_row(row) if row else None

    def list_courses(self) -> list[Course]:
        with SessionLocal() as db:
            rows = db.scalars(select(CourseRow).order_by(CourseRow.created_at.desc())).all()
            return [_course_from_row(row) for row in rows]

    def list_courses_by_teacher(self, teacher_user_id: str) -> list[Course]:
        with SessionLocal() as db:
            rows = db.scalars(
                select(CourseRow)
                .where(CourseRow.teacher_user_id == teacher_user_id)
                .order_by(CourseRow.created_at.desc())
            ).all()
            return [_course_from_row(row) for row in rows]

    def course_submission_count(self, course_id: str) -> int:
        with SessionLocal() as db:
            return count_reports_for_course(db, course_id)

    def course_stats(self, course_id: str) -> dict[str, int]:
        with SessionLocal() as db:
            report_rows = _ordered_reports(db, ReportRow.course_id == course_id, ReportRow.source_analysis_id.is_(None))
            rows = _latest_rows_by_student(report_rows)
            student_keys = {
                row.student_user_id or row.student_name.strip()
                for row in rows
                if row.student_user_id or row.student_name.strip()
            }
            return {
                "submission_count": len(rows),
                "student_count": max(len(student_keys), self.course_enrollment_count(course_id)),
                "analyzed_count": sum(1 for row in rows if row.status == AnalysisStatus.completed),
                "summarized_count": sum(
                    1
                    for row in rows
                    if isinstance(row.result, dict) and bool(row.result.get("voice_qa_summary"))
                ),
            }

    def course_enrollment_count(self, course_id: str) -> int:
        with SessionLocal() as db:
            return len(
                db.scalars(
                    select(CourseEnrollmentRow.student_user_id).where(CourseEnrollmentRow.course_id == course_id)
                ).all()
            )

    def enroll_course(self, course_id: str, student_user_id: str, student_name: str) -> Course | None:
        with SessionLocal() as db:
            course = db.get(CourseRow, course_id)
            if course is None:
                return None
            exists = db.scalar(
                select(CourseEnrollmentRow)
                .where(CourseEnrollmentRow.course_id == course_id)
                .where(CourseEnrollmentRow.student_user_id == student_user_id)
            )
            if exists is None:
                db.add(
                    CourseEnrollmentRow(
                        id=uuid4().hex,
                        course_id=course_id,
                        student_user_id=student_user_id,
                        student_name=student_name,
                    )
                )
                db.commit()
            return _course_from_row(course)

    def list_enrolled_courses(self, student_user_id: str) -> list[Course]:
        with SessionLocal() as db:
            rows = db.scalars(
                select(CourseRow)
                .join(CourseEnrollmentRow, CourseEnrollmentRow.course_id == CourseRow.id)
                .where(CourseEnrollmentRow.student_user_id == student_user_id)
                .order_by(CourseEnrollmentRow.created_at.desc())
            ).all()
            return [_course_from_row(row) for row in rows]

    def authenticate_user(self, username: str, password: str) -> UserOut | None:
        with SessionLocal() as db:
            row = db.scalar(select(UserRow).where(UserRow.username == username.strip()))
            if row is None or row.password_hash != hash_password(password):
                return None
            return _user_from_row(row)

    def create_user(self, username: str, password: str, display_name: str = "") -> UserOut | None:
        normalized_username = username.strip()
        if not normalized_username or not password:
            return None
        with SessionLocal() as db:
            exists = db.scalar(select(UserRow).where(UserRow.username == normalized_username))
            if exists is not None:
                return None
            row = UserRow(
                id=uuid4().hex,
                username=normalized_username,
                password_hash=hash_password(password),
                display_name=display_name.strip() or normalized_username,
                role=UserRole.student,
            )
            db.add(row)
            db.commit()
            db.refresh(row)
            return _user_from_row(row)

    def list_users(self) -> list[UserOut]:
        with SessionLocal() as db:
            rows = db.scalars(select(UserRow).order_by(UserRow.created_at.desc())).all()
            return [_user_from_row(row) for row in rows]

    def update_user_role(self, user_id: str, role: UserRole) -> UserOut | None:
        with SessionLocal() as db:
            row = db.get(UserRow, user_id)
            if row is None:
                return None
            row.role = role
            db.commit()
            db.refresh(row)
            return _user_from_row(row)

    def add_qa_record(self, report_id: str, question: str, answer: str, user_id: str | None) -> QARecord:
        record = QARecord(
            id=uuid4().hex,
            report_id=report_id,
            question=question.strip(),
            answer=answer.strip(),
            created_by_user_id=user_id,
        )
        with SessionLocal() as db:
            db.add(
                QARecordRow(
                    id=record.id,
                    report_id=record.report_id,
                    question=record.question,
                    answer=record.answer,
                    created_by_user_id=record.created_by_user_id,
                    created_at=record.created_at,
                )
            )
            db.commit()
        return record

    def list_qa_records(self, report_id: str) -> list[QARecord]:
        with SessionLocal() as db:
            rows = db.scalars(
                select(QARecordRow)
                .where(QARecordRow.report_id == report_id)
                .order_by(QARecordRow.created_at.asc())
            ).all()
            return [
                QARecord(
                    id=row.id,
                    report_id=row.report_id,
                    question=row.question,
                    answer=row.answer,
                    created_by_user_id=row.created_by_user_id,
                    created_at=row.created_at,
                )
                for row in rows
            ]

    def _update_status(
        self,
        session_id: str,
        status: AnalysisStatus,
        *,
        result: dict | None = None,
        error: str | None = None,
    ) -> None:
        with SessionLocal() as db:
            row = db.get(ReportRow, session_id)
            if row is None:
                return
            row.status = status
            row.error = error
            if result is not None:
                row.result = result
            db.commit()


def _report_from_row(row: ReportRow) -> ReportSession:
    return ReportSession(
        id=row.id,
        course_id=row.course_id,
        student_user_id=row.student_user_id,
        student_name=row.student_name,
        student_number=row.student_number or "",
        batch_id=row.batch_id,
        source_analysis_id=row.source_analysis_id,
        save_markdown=bool(row.save_markdown),
        round_state=row.round_state,
        course_name=row.course_name,
        assignment_name=row.assignment_name,
        assignment_requirements=row.assignment_requirements,
        original_filename=row.original_filename,
        stored_path=Path(row.stored_path),
        stage_id=row.stage_id or "all",
        submission_files=row.submission_files or [],
        assignment_spec=row.assignment_spec or {},
        created_at=row.created_at,
        status=row.status,
        result=row.result,
        error=row.error,
    )


def _latest_rows_by_student(rows: list[ReportRow]) -> list[ReportRow]:
    latest: dict[str, ReportRow] = {}
    for row in rows:
        key = f"{row.student_user_id or row.student_number or row.student_name.strip() or row.id}:{row.stage_id or 'all'}"
        if key not in latest:
            latest[key] = row
    return list(latest.values())


def _course_from_row(row: CourseRow) -> Course:
    return Course(
        id=row.id,
        name=row.name,
        teacher_name=row.teacher_name,
        teacher_user_id=row.teacher_user_id,
        assignment_name=row.assignment_name,
        assignment_requirements=row.assignment_requirements,
        assignment_spec=row.assignment_spec or {},
        created_at=row.created_at,
    )


def _user_from_row(row: UserRow) -> UserOut:
    return UserOut(
        id=row.id,
        username=row.username,
        display_name=row.display_name,
        role=row.role,
    )


store = MySQLStore()
