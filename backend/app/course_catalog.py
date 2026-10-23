"""Git-tracked course definitions, applied idempotently to each local database."""
from __future__ import annotations

import json
from pathlib import Path

from sqlalchemy import select

CATALOG_DIR = Path(__file__).resolve().parents[2] / "data" / "courses"


def seed_courses() -> list[str]:
    from backend.app.database import CourseRow, ReportRow, SessionLocal, UserRow
    from backend.app.services.assessment import is_compiler_progress
    from backend.app.services.compiler_migration import migrate_analysis

    loaded = []
    with SessionLocal() as db:
        for path in sorted(CATALOG_DIR.glob("*.json")):
            catalog = json.loads(path.read_text(encoding="utf-8"))
            owner = db.scalar(select(UserRow).where(UserRow.username == catalog["owner_username"]))
            if owner is None:
                raise RuntimeError(f"课程种子负责人账号不存在：{catalog['owner_username']}")
            row = db.get(CourseRow, catalog["id"])
            if row is None:
                row = CourseRow(id=catalog["id"])
                db.add(row)
            # Only reserved, catalog-managed IDs are synchronized. Other courses are untouched.
            row.name = catalog["name"]
            row.teacher_name = catalog["teacher_name"]
            row.teacher_user_id = owner.id
            row.assignment_name = catalog["assignment_name"]
            row.assignment_requirements = catalog["assignment_requirements"]
            row.assignment_spec = catalog["assignment_spec"]
            if is_compiler_progress(catalog["assignment_spec"]):
                for report in db.scalars(select(ReportRow).where(ReportRow.course_id == row.id, ReportRow.source_analysis_id.is_(None))):
                    if isinstance(report.result, dict) and report.result.get("stage_assessments"):
                        report.result = migrate_analysis(report.result, catalog["assignment_spec"], course_name=row.name,
                            previous_spec=report.assignment_spec or {}, previous_stage=report.stage_id,
                            previous_requirements=report.assignment_requirements)
                    report.assignment_spec = catalog["assignment_spec"]
                    # Uploads store trimmed text; don't rewrite a snapshot for whitespace alone.
                    if report.assignment_requirements.strip() != catalog["assignment_requirements"].strip():
                        report.assignment_requirements = catalog["assignment_requirements"]
                    report.assignment_name = catalog["assignment_name"]
                    report.stage_id = "all"
            loaded.append(row.id)
        db.commit()
    return loaded
