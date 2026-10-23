"""Delete only server-owned files for a single analysis and its interview rounds.

The pending marker is committed before staging files. A failed filesystem cleanup
or DB commit keeps the entry available for retry, rather than reporting success.
"""
from __future__ import annotations

import os
from pathlib import Path
import re
import shutil

from backend.app.services import evaluation_archive
from backend.app.services.evaluation_lifecycle import evaluation_lock


class DeletionError(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _check_path(path: Path, boundary: Path) -> None:
    # Resolve parents to reject symlink escapes. The leaf itself is staged/unlinked
    # without following it, so deleting an owned symlink cannot delete its target.
    if not path.is_absolute() or ".." in path.parts or path == boundary or not path.parent.resolve().is_relative_to(boundary.resolve()):
        raise DeletionError("关联文件路径超出系统材料/评价目录，已停止删除。")


def deletion_paths(family: list, upload_dir: Path) -> list[tuple[Path, Path]]:
    source = family[0]
    source_id = source.id
    if not re.fullmatch(r"[a-zA-Z0-9_-]{1,64}", source_id):
        raise DeletionError("分析编号无效，已停止删除。")
    upload_dir = upload_dir.absolute()
    archive_dir = evaluation_archive.ARCHIVE_DIR.absolute()
    owned_upload = upload_dir / source_id
    targets: dict[Path, Path] = {owned_upload: upload_dir}
    for session in family:
        material = session.stored_path.absolute()
        _check_path(material, upload_dir)
        if material.parent == upload_dir:
            # Compatibility for an old standalone upload, only its exact file.
            targets[material] = upload_dir
        elif not material.is_relative_to(owned_upload):
            raise DeletionError("上传材料不属于当前分析的独立目录，已停止删除。")
        for item in session.submission_files:
            if item.get("stored_path"):
                item_path = Path(item["stored_path"]).absolute()
                _check_path(item_path, upload_dir)
                if not item_path.is_relative_to(owned_upload) and item_path != material:
                    raise DeletionError("文件清单含其他分析的材料，已停止删除。")
        try:
            archive = evaluation_archive.archive_path(session).absolute()
        except ValueError as exc:
            raise DeletionError("评价归档路径无效，已停止删除。") from exc
        targets[archive.parent] = archive_dir
        saved = (session.result or {}).get("_markdown_export", {}).get("path")
        if saved:
            saved_path = Path(saved).absolute()
            _check_path(saved_path, archive_dir)
            if saved_path.parent.name != f"analysis_{source_id}" or saved_path.name not in {"analysis.md", f"round_{session.id}.md"}:
                raise DeletionError("已保存的 Markdown 不属于当前分析，已停止删除。")
            targets[saved_path.parent] = archive_dir
    for path, boundary in targets.items():
        _check_path(path, boundary)
        _check_path(staged_path(path, source_id), boundary)
    return list(targets.items())


def staged_path(path: Path, source_id: str) -> Path:
    return path.with_name(f".{path.name}.deleting-{source_id}")


def _family(store, session_id: str) -> list:
    source = store.get(session_id)
    if source is None:
        raise DeletionError("分析不存在或已删除", 404)
    if source.source_analysis_id:
        raise DeletionError("请从分析库删除原作业分析，其问答轮次会一并删除。", 400)
    family = [source, *store.list_interviews(source.id)]
    if any(item.round_state in {"running", "summarizing"} for item in family):
        raise DeletionError("该分析正在语音问答或生成评分，请结束后再删除。")
    return family


def deletion_preview(store, session_id: str, upload_dir: Path) -> dict:
    lock = evaluation_lock(session_id)
    if not lock.acquire(blocking=False):
        raise DeletionError("该分析正在使用，请稍后再删除。")
    try:
        family = _family(store, session_id)
        deletion_paths(family, upload_dir)
        return dict(id=session_id, student_name=family[0].student_name,
                    original_filename=family[0].original_filename, interview_count=len(family) - 1,
                    qa_record_count=store.count_family_qa([item.id for item in family]))
    finally:
        lock.release()


def delete_analysis(store, session_id: str, upload_dir: Path) -> dict:
    lock = evaluation_lock(session_id)
    if not lock.acquire(blocking=False):
        raise DeletionError("该分析正在使用，请稍后再删除。")
    try:
        family = _family(store, session_id)
        paths = deletion_paths(family, upload_dir)
        ids = [item.id for item in family]
        # Refuse to remove a material still referenced by a different analysis.
        if store.has_external_material_references(ids, [path for path, _ in paths]):
            raise DeletionError("关联材料仍被其他分析引用，已停止删除。")
        qa_count = store.count_family_qa(ids)
        store.prepare_analysis_deletion(session_id)
        try:
            for path, boundary in paths:
                stage = staged_path(path, session_id)
                _check_path(stage, boundary)
                if path.exists() or path.is_symlink():
                    if stage.exists() or stage.is_symlink():
                        raise OSError("发现重复的清理目录，请重试或检查本地文件。")
                    os.replace(path, stage)
            for path, boundary in paths:
                stage = staged_path(path, session_id)
                _check_path(stage, boundary)
                if stage.is_symlink() or stage.is_file():
                    stage.unlink()
                elif stage.exists():
                    shutil.rmtree(stage)
            store.finish_analysis_deletion(session_id)
        except Exception as exc:
            store.patch_evaluation(session_id, {"_deletion_error": "本地文件或记录清理失败，请点击重试删除。"})
            raise DeletionError("删除尚未完成，条目已暂停使用。请重试删除以完成文件和记录清理。", 503) from exc
        # Remove empty student/course folders, stopping strictly at the managed root.
        for path, boundary in paths:
            parent = path.parent
            while parent != boundary and parent.is_relative_to(boundary):
                try:
                    _check_path(parent, boundary)
                    parent.rmdir()
                except (OSError, DeletionError):
                    break
                parent = parent.parent
        return dict(deleted=True, id=session_id, interview_count=len(ids) - 1, qa_record_count=qa_count)
    finally:
        lock.release()
