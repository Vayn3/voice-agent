"""Deletion must clean the entire analysis family without touching other students/files."""
from __future__ import annotations

import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend.app import main
from backend.app.models import AnalysisStatus, ReportSession, SystemConfigIn
from backend.app.services import analysis_deletion, evaluation_archive
from backend.app.services.evaluation_lifecycle import evaluation_lock
import test_lab_workflow as workflow


class AnalysisDeletionTests(unittest.TestCase):
    def setUp(self):
        workflow.DatabaseAPITests.setUp(self)
        self.archive_root = Path(self.temp.name) / "student-evaluations"
        self.archive_patch = patch.object(evaluation_archive, "ARCHIVE_DIR", self.archive_root)
        self.archive_patch.start()

    def tearDown(self):
        self.archive_patch.stop()
        workflow.DatabaseAPITests.tearDown(self)

    def analysis(self, name="学生甲"):
        response = self.client.post("/api/courses/COMP2026/sessions", data={"student_name": name},
                                    files={"report_file": ("compiler.c", b"int main(){}", "text/plain")})
        self.assertEqual(response.status_code, 200, response.text)
        source = main.store.get(response.json()["session"]["id"])
        self.client.post(f"/api/sessions/{source.id}/markdown")
        return main.store.get(source.id)

    def interview(self, source):
        response = self.client.post(f"/api/sessions/{source.id}/interviews", json={"save_markdown": True})
        self.assertEqual(response.status_code, 200, response.text)
        return main.store.get(response.json()["session"]["id"])

    def test_deletes_analysis_all_rounds_qa_and_files_but_retains_same_student_other_analysis(self):
        source, retained = self.analysis(), self.analysis()
        first, second = self.interview(source), self.interview(source)
        for session in [source, first, second, retained]:
            main.store.add_qa_record(session.id, "问题", "回答", None)
        (source.stored_path.parent / "generated-audio.wav").write_bytes(b"synthetic audio")
        preview = self.client.get(f"/api/sessions/{source.id}/deletion-preview")
        self.assertEqual(preview.status_code, 200, preview.text)
        self.assertEqual(preview.json()["interview_count"], 2)
        self.assertEqual(preview.json()["qa_record_count"], 3)
        self.assertTrue(source.stored_path.is_file())
        response = self.client.delete(f"/api/sessions/{source.id}")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()["interview_count"], 2)
        for item in [source, first, second]:
            self.assertIsNone(main.store.get(item.id))
            self.assertEqual(main.store.list_qa_records(item.id), [])
            self.assertEqual(self.client.get(f"/api/sessions/{item.id}").status_code, 404)
            self.assertEqual(self.client.get(f"/api/sessions/{item.id}/markdown").status_code, 404)
        self.assertFalse(source.stored_path.parent.exists())
        self.assertFalse(evaluation_archive.archive_path(source).parent.exists())
        self.assertTrue(retained.stored_path.exists())
        self.assertTrue(evaluation_archive.archive_path(retained).exists())
        self.assertEqual(len(main.store.list_qa_records(retained.id)), 1)
        self.assertEqual([row.id for row in main.store.list()], [retained.id])

    def test_cleans_batch_references_and_does_not_reintroduce_deleted_entries(self):
        with patch.object(main, "_enqueue_analysis", side_effect=main._analyze_in_background):
            response = self.client.post("/api/courses/COMP2026/batch-analyses",
                data={"students": json.dumps([dict(student_name="A", file_indices=[0]), dict(student_name="B", file_indices=[1])])},
                files=[("submission_files", ("a.c", b"int a;", "text/plain")), ("submission_files", ("b.c", b"int b;", "text/plain"))])
        batch = response.json()
        old_items = main.store.get_batch(batch["id"])["items"]
        a, b = [item["session_id"] for item in batch["items"]]
        self.assertEqual(self.client.delete(f"/api/sessions/{a}").status_code, 200)
        main.store.update_batch_items(batch["id"], old_items)
        remaining = self.client.get(f"/api/analysis-batches/{batch['id']}").json()["items"]
        self.assertEqual([item["session_id"] for item in remaining], [b])
        self.assertEqual(self.client.delete(f"/api/sessions/{b}").status_code, 200)
        self.assertEqual(self.client.get(f"/api/analysis-batches/{batch['id']}").status_code, 404)

    def test_active_voice_or_grade_blocks_deletion(self):
        source = self.analysis()
        child = self.interview(source)
        main.store.claim_interview(child.id)
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 409)
        self.assertTrue(source.stored_path.exists())
        main.store.patch_evaluation(child.id, round_state="summarizing")
        self.assertEqual(self.client.get(f"/api/sessions/{source.id}/deletion-preview").status_code, 409)
        main.store.patch_evaluation(child.id, round_state="finished")
        with evaluation_lock(source.id):
            self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 409)
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)

    def test_restart_releases_interrupted_grading_for_deletion(self):
        source = self.analysis()
        child = self.interview(source)
        main.store.patch_evaluation(child.id, round_state="summarizing")
        main.store.recover_evaluations()
        self.assertEqual(main.store.get(child.id).round_state, "interrupted")
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)

    def test_rejected_duplicate_voice_connection_cannot_erase_existing_round(self):
        source = self.analysis()
        child = self.interview(source)
        original = {**child.result, "voice_transcript": [{"role": "student", "text": "原轮次文字"}],
                    "voice_interview": {"record_ids": ["existing-record"]}}
        main.store.patch_evaluation(child.id, original)
        main.store.claim_interview(child.id)
        provider = SimpleNamespace(connect=AsyncMock(), finish_session=AsyncMock(), finish_connection=AsyncMock(), close=AsyncMock())
        coach = SimpleNamespace(close=AsyncMock())
        with patch.object(main, "RealtimeDialogClient", return_value=provider), \
             patch.object(main, "DialogueCoach", return_value=coach), \
             patch.object(main.config_store, "read_private", return_value=SystemConfigIn()):
            with self.client.websocket_connect(f"/api/sessions/{child.id}/voice-qa") as websocket:
                self.assertEqual(websocket.receive_json()["type"], "error")
        provider.connect.assert_not_awaited()
        self.assertEqual(main.store.get(child.id).result, original)
        self.assertEqual(main.store.get(child.id).round_state, "running")

    def test_child_round_cannot_delete_shared_source_material(self):
        source = self.analysis()
        child = self.interview(source)
        self.assertEqual(self.client.delete(f"/api/sessions/{child.id}").status_code, 400)
        self.assertTrue(source.stored_path.exists())
        self.assertIsNotNone(main.store.get(child.id))

    def test_missing_files_and_repeated_requests_are_safe(self):
        source = self.analysis()
        evaluation_archive.archive_path(source).unlink()
        source.stored_path.unlink()
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 404)
        self.assertTrue(main.UPLOAD_DIR.is_dir())

    def test_cleanup_failure_keeps_retryable_marker_and_blocks_file_recreation(self):
        source = self.analysis()
        child = self.interview(source)
        with patch.object(analysis_deletion.shutil, "rmtree", side_effect=PermissionError("test permission failure")):
            response = self.client.delete(f"/api/sessions/{source.id}")
        self.assertEqual(response.status_code, 503)
        self.assertTrue(main.store.get(source.id).result["_deletion_pending"])
        self.assertTrue(self.client.get("/api/sessions").json()[0]["deletion_pending"])
        self.assertEqual(self.client.get(f"/api/sessions/{source.id}").status_code, 409)
        self.assertEqual(self.client.post(f"/api/sessions/{source.id}/interviews", json={}).status_code, 409)
        self.assertEqual(self.client.post(f"/api/sessions/{child.id}/markdown").status_code, 409)
        with patch.object(main, "analyze_report_file", side_effect=AssertionError("不得重新分析")):
            main._analyze_in_background(source.id)
        main._save_markdown_if_enabled(child.id)
        self.assertFalse(evaluation_archive.archive_path(child).exists())
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)
        self.assertIsNone(main.store.get(child.id))
        self.assertFalse(analysis_deletion.staged_path(source.stored_path.parent, source.id).exists())

    def test_failed_db_finish_can_be_retried_after_files_are_gone(self):
        source = self.analysis()
        child = self.interview(source)
        main.store.add_qa_record(child.id, "问题", "回答", None)
        with patch.object(main.store, "finish_analysis_deletion", side_effect=RuntimeError("test DB unavailable")):
            self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 503)
        self.assertIsNotNone(main.store.get(child.id))
        self.assertFalse(source.stored_path.parent.exists())
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)
        self.assertEqual(main.store.list_qa_records(child.id), [])

    def test_inflight_analysis_cannot_resurrect_deleted_result_or_markdown(self):
        source = self.analysis()
        main.store._update_status(source.id, AnalysisStatus.pending)
        def analyze(**kwargs):
            self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)
            kwargs["progress_callback"]({"phase": "reviewing", "total_files": 1})
            return source.result
        with patch.object(main, "analyze_report_file", side_effect=analyze) as worker:
            main._analyze_in_background(source.id)
            main._analyze_in_background(source.id)  # a queued copy also becomes a no-op
        self.assertEqual(worker.call_count, 1)
        self.assertIsNone(main.store.get(source.id))
        self.assertFalse(evaluation_archive.archive_path(source).parent.exists())

    def test_unsafe_upload_path_or_archive_path_cannot_delete_external_files(self):
        for field in ["upload", "archive"]:
            with self.subTest(field=field), tempfile.TemporaryDirectory() as outside:
                source = self.analysis()
                protected = Path(outside) / "keep.txt"
                protected.write_text("must keep")
                with self.factory() as db:
                    row = db.get(workflow.database.ReportRow, source.id)
                    if field == "upload": row.stored_path = str(protected)
                    else: row.result = {**row.result, "_markdown_export": {"path": str(protected)}}
                    db.commit()
                self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 409)
                self.assertEqual(protected.read_text(), "must keep")
                self.assertIsNotNone(main.store.get(source.id))
                self.assertTrue(source.stored_path.exists())

    def test_shared_materials_referenced_by_another_analysis_are_preserved(self):
        source = self.analysis()
        other = source.model_copy(update={"id": "other-analysis", "result": {}, "save_markdown": False})
        main.store.add(other)
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 409)
        self.assertTrue(source.stored_path.exists())
        self.assertIsNotNone(main.store.get(source.id))

    def test_legacy_single_upload_deletes_only_its_exact_file(self):
        legacy = main.UPLOAD_DIR / "legacy-report.pdf"
        unrelated = main.UPLOAD_DIR / "keep.pdf"
        legacy.write_bytes(b"legacy"); unrelated.write_bytes(b"keep")
        source = ReportSession(id="legacy-report", student_name="旧报告", course_name="测试", assignment_name="测试",
                               original_filename="legacy-report.pdf", stored_path=legacy, status="failed")
        main.store.add(source)
        self.assertEqual(self.client.delete(f"/api/sessions/{source.id}").status_code, 200)
        self.assertFalse(legacy.exists())
        self.assertEqual(unrelated.read_bytes(), b"keep")


if __name__ == "__main__": unittest.main()
