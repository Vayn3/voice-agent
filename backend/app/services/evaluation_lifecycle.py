"""Serialize local file/record mutations for one analysis family."""
from __future__ import annotations

from contextlib import contextmanager
from threading import RLock

_locks: dict[str, RLock] = {}


def evaluation_lock(source_id: str):
    return _locks.setdefault(source_id, RLock())


class EvaluationUnavailable(ValueError):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


@contextmanager
def evaluation_access(store, session_id: str):
    session = store.get(session_id)
    if session is None:
        raise EvaluationUnavailable("分析或问答已删除", 404)
    source_id = session.source_analysis_id or session.id
    with evaluation_lock(source_id):
        session = store.get(session_id)
        source = store.get(source_id)
        if session is None or source is None:
            raise EvaluationUnavailable("分析或问答已删除", 404)
        if (source.result or {}).get("_deletion_pending"):
            raise EvaluationUnavailable("该分析正在删除，请返回分析库完成删除。")
        yield session
