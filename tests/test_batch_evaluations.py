"""Batch ownership, independent interview snapshots, persistence and opt-in local archives."""
from __future__ import annotations

import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import unittest

from backend.app import main
from backend.app.models import SystemConfigIn
from backend.app.services import evaluation_archive
from backend.app.services.dialogue_coach import CoachingReply
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response
from websockets.datastructures import Headers
import test_lab_workflow as workflow


class BatchEvaluationTests(unittest.TestCase):
    def setUp(self):
        workflow.DatabaseAPITests.setUp(self)
        self.archive_root = Path(self.temp.name) / "student-evaluations"
        self.extra = [patch.object(evaluation_archive, "ARCHIVE_DIR", self.archive_root),
                      patch.object(main, "_enqueue_analysis", side_effect=main._analyze_in_background)]
        for item in self.extra:
            item.start()

    def tearDown(self):
        for item in reversed(self.extra):
            item.stop()
        workflow.DatabaseAPITests.tearDown(self)

    def analysis(self, name="学生甲"):
        response = self.client.post("/api/courses/COMP2026/sessions", data={"student_name": name},
                                    files={"report_file": ("compiler.c", b"int main(){}", "text/plain")})
        self.assertEqual(response.status_code, 200, response.text)
        return main.store.get(response.json()["session"]["id"])

    def fork(self, source, archive=False):
        response = self.client.post(f"/api/sessions/{source.id}/interviews", json={"save_markdown": archive})
        self.assertEqual(response.status_code, 200, response.text)
        return main.store.get(response.json()["session"]["id"])

    def test_batch_routes_files_per_student_and_retains_individual_upload_errors(self):
        response = self.client.post("/api/courses/COMP2026/batch-analyses",
            data={"students": json.dumps([dict(student_name="学生甲", student_number="001", file_indices=[0, 1]),
                                          dict(student_name="学生乙", student_number="002", file_indices=[2]),
                                          dict(student_name="学生丙", student_number="003", file_indices=[3])]), "save_markdown": "true"},
            files=[("submission_files", ("alpha.c", b"int alpha;", "text/plain")),
                   ("submission_files", ("report.md", b"# Alpha", "text/plain")),
                   ("submission_files", ("beta.c", b"int beta;", "text/plain")),
                   ("submission_files", ("bad.zip", b"not a zip", "application/zip"))])
        self.assertEqual(response.status_code, 200, response.text)
        batch = self.client.get(f"/api/analysis-batches/{response.json()['id']}").json()
        first, second, third = batch["items"]
        self.assertTrue(third["error"])
        self.assertIsNone(third["session_id"])
        self.assertEqual(first["session"]["status"], "completed")
        self.assertEqual(second["session"]["status"], "completed")
        a, b = main.store.get(first["session_id"]), main.store.get(second["session_id"])
        self.assertEqual({f["name"] for f in a.submission_files}, {"alpha.c", "report.md"})
        self.assertEqual({f["name"] for f in b.submission_files}, {"beta.c"})
        self.assertNotEqual(a.stored_path.parent, b.stored_path.parent)
        self.assertNotEqual(evaluation_archive.archive_path(a).parent, evaluation_archive.archive_path(b).parent)
        self.assertTrue(evaluation_archive.archive_path(a).is_file())
        self.assertIn("学生甲", evaluation_archive.archive_path(a).read_text())

    def test_file_reuse_missing_indices_and_duplicate_identity_are_rejected_before_saving(self):
        for entries in [
            [dict(student_name="A", file_indices=[0]), dict(student_name="B", file_indices=[0])],
            [dict(student_name="A", file_indices=[-1])],
            [dict(student_name="A", file_indices=[1])],
            [dict(student_name="A", student_number="001", file_indices=[0]), dict(student_name="B", student_number="001", file_indices=[1])],
        ]:
            with self.subTest(entries=entries):
                response = self.client.post("/api/courses/COMP2026/batch-analyses", data={"students": json.dumps(entries)},
                    files=[("submission_files", ("a.c", b"a", "text/plain")), ("submission_files", ("b.c", b"b", "text/plain"))])
                self.assertEqual(response.status_code, 400, response.text)
                self.assertEqual(main.store.list(), [])

    def test_cached_analysis_forks_without_model_calls_and_previous_qa_is_not_inherited(self):
        source = self.analysis()
        original = {**source.result, "voice_qa_summary": "旧总结", "final_assessment": {"final_score": 42},
                    "voice_transcript": [{"role": "student", "text": "其他轮的答案"}],
                    "interview_evidence": [{"answer": "旧答案"}], "previous_interviews": [{"summary": "旧评分"}]}
        main.store.update_result(source.id, original)
        with patch.object(main, "analyze_report_file", side_effect=AssertionError("不得重复分析")):
            first, second = self.fork(source), self.fork(source)
        self.assertNotEqual(first.id, second.id)
        self.assertEqual(first.result["question_plan"], source.result["question_plan"])
        for child in [first, second]:
            self.assertEqual(child.source_analysis_id, source.id)
            self.assertEqual(child.round_state, "ready")
            self.assertNotIn("final_assessment", child.result)
            self.assertNotIn("voice_transcript", child.result)
            self.assertNotIn("interview_evidence", child.result)
            self.assertEqual(main.store.list_qa_records(child.id), [])
        main.store.add_qa_record(first.id, "第一轮问题", "第一轮答案", None)
        self.assertEqual(main.store.list_qa_records(second.id), [])
        self.assertEqual(main.store.get(source.id).result, original)
        self.assertEqual(len(self.client.get(f"/api/sessions/{source.id}/interviews").json()), 2)
        self.assertEqual([item.id for item in main.store.list()], [source.id])
        self.assertEqual(main.store.course_submission_count("COMP2026"), 1)

    def test_forking_a_round_resolves_original_analysis_and_cannot_claim_same_round_twice(self):
        source = self.analysis()
        first = self.fork(source)
        second = self.fork(first)
        self.assertEqual(second.source_analysis_id, source.id)
        self.assertTrue(main.store.claim_interview(first.id))
        self.assertFalse(main.store.claim_interview(first.id))
        self.assertTrue(main.store.claim_interview(second.id))

    def test_archive_is_opt_in_and_each_round_uses_a_separate_file(self):
        source = self.analysis()
        first, second = self.fork(source), self.fork(source)
        self.assertFalse(self.archive_root.exists())
        main.store.patch_evaluation(first.id, {"voice_transcript": [{"role": "teacher", "text": "第一轮引导"},
                                                                  {"role": "student", "text": "第一轮的独立回答"}]})
        saved = self.client.post(f"/api/sessions/{first.id}/markdown")
        self.assertEqual(saved.status_code, 200, saved.text)
        first_path = evaluation_archive.archive_path(first)
        content = first_path.read_text()
        self.assertIn("第一轮的独立回答", content)
        self.assertIn("完整结构化分析", content)
        self.assertIn("尚未生成本轮总结评分", content)
        self.assertEqual(self.client.get(f"/api/sessions/{first.id}/markdown").status_code, 200)
        self.assertFalse(evaluation_archive.archive_path(second).exists())
        self.client.post(f"/api/sessions/{second.id}/markdown")
        self.assertNotEqual(first_path, evaluation_archive.archive_path(second))
        self.assertEqual(content, first_path.read_text())
        self.client.put(f"/api/sessions/{first.id}/archive-preference", json={"enabled": False})
        self.assertFalse(main.store.get(first.id).save_markdown)
        self.assertEqual(content, first_path.read_text())

    def test_summary_saves_only_its_round_and_updates_its_markdown(self):
        source = self.analysis()
        first, second = self.fork(source, True), self.fork(source)
        record = main.store.add_qa_record(first.id, "只属于第一轮", "第一轮回答", None)
        main.store.add_qa_record(second.id, "只属于第二轮", "第二轮回答", None)
        main.store.patch_evaluation(first.id, {"voice_interview": {"plan_version": first.result["interview_policy"]["plan_version"], "record_ids": [record.id]}})
        grade = workflow.assessment_fixture([], record.id)
        grade.update(final_score=88, status="completed")
        with patch.object(main, "summarize_voice_qa", return_value=grade) as summarize:
            response = self.client.post(f"/api/sessions/{first.id}/voice-qa-summary")
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual([r["id"] for r in summarize.call_args.kwargs["qa_records"]], [record.id])
        self.assertIn("88", evaluation_archive.archive_path(first).read_text())
        self.assertNotIn("第二轮回答", evaluation_archive.archive_path(first).read_text())
        self.assertNotIn("final_assessment", main.store.get(second.id).result)
        self.assertEqual(main.store.get(source.id).result, source.result)

    def test_summary_failure_preserves_transcript_and_archive_instead_of_faking_a_score(self):
        source = self.analysis()
        child = self.fork(source, True)
        record = main.store.add_qa_record(child.id, "我的问题", "我的回答", None)
        main.store.patch_evaluation(child.id, {"voice_interview": {"plan_version": child.result["interview_policy"]["plan_version"], "record_ids": [record.id]}})
        with patch.object(main, "summarize_voice_qa", side_effect=RuntimeError("model unavailable")):
            response = self.client.post(f"/api/sessions/{child.id}/voice-qa-summary")
        self.assertEqual(response.status_code, 502)
        content = evaluation_archive.archive_path(child).read_text()
        self.assertIn("我的回答", content)
        self.assertIn("model unavailable", content)
        self.assertNotIn("final_assessment", main.store.get(child.id).result)

    def test_archive_paths_resist_traversal_and_student_number_prevents_same_name_collision(self):
        source = self.analysis("../../相同姓名")
        first = source.model_copy(update={"student_number": "001"})
        second = source.model_copy(update={"student_number": "002"})
        self.assertTrue(evaluation_archive.archive_path(first).resolve().is_relative_to(self.archive_root.resolve()))
        self.assertNotEqual(evaluation_archive.archive_path(first), evaluation_archive.archive_path(second))
        unsafe = source.model_copy(update={"source_analysis_id": "../../escape"})
        with self.assertRaises(ValueError): evaluation_archive.archive_path(unsafe)

    def test_recovery_finds_unfinished_analysis_and_marks_open_round_interrupted(self):
        source = self.analysis()
        child = self.fork(source)
        main.store.claim_interview(child.id)
        main.store.mark_processing(source.id)
        self.assertEqual(main.store.recover_evaluations(), [source.id])
        self.assertEqual(main.store.get(child.id).round_state, "interrupted")

    def test_startup_catalog_preserves_existing_trimmed_requirement_snapshot(self):
        source = self.analysis()
        original = source.assignment_requirements
        workflow.seed_courses()
        self.assertEqual(main.store.get(source.id).assignment_requirements, original)

    def test_browser_disconnect_saves_every_emitted_turn_and_keeps_other_round_clean(self):
        source = self.analysis()
        child, untouched = self.fork(source, True), self.fork(source)
        class Provider:
            def __init__(self): self.events = asyncio.Queue()
            async def connect(self): pass
            async def say_hello(self, text): pass
            async def speak_text(self, text): pass
            async def send_audio(self, data):
                await self.events.put(dict(message_type="SERVER_FULL_RESPONSE", event=451, payload_msg={"text": "我按输入和输出检查词法记号"}))
                await self.events.put(dict(message_type="SERVER_FULL_RESPONSE", event=459, payload_msg={}))
            async def receive(self): return await self.events.get()
            async def finish_session(self): pass
            async def finish_connection(self): pass
            async def close(self): pass
        coach = SimpleNamespace(respond=AsyncMock(return_value=CoachingReply(feedback="你已经提到了验证输入输出。", question="能举一个小例子吗？", understanding="partial", support="hint")), close=AsyncMock())
        with patch.object(main, "RealtimeDialogClient", side_effect=lambda **kwargs: Provider()), \
             patch.object(main, "DialogueCoach", return_value=coach), \
             patch.object(main.config_store, "read_private", return_value=SystemConfigIn()):
            with self.client.websocket_connect(f"/api/sessions/{child.id}/voice-qa") as websocket:
                self.assertEqual(websocket.receive_json()["type"], "ready")
                self.assertEqual(websocket.receive_json()["type"], "model_text")
                websocket.receive_json()  # initial interview progress
                websocket.send_bytes(b"synthetic-test-audio")
                for _ in range(10):
                    event = websocket.receive_json()
                    if event["type"] == "model_text": break
                self.assertIn("小例子", event["text"])
        saved = main.store.get(child.id)
        self.assertEqual(saved.round_state, "interrupted")
        self.assertEqual([m["role"] for m in saved.result["voice_transcript"]], ["teacher", "student", "teacher"])
        self.assertEqual(len(main.store.list_qa_records(child.id)), 1)
        self.assertIn("小例子", evaluation_archive.archive_path(saved).read_text())
        self.assertEqual(main.store.list_qa_records(untouched.id), [])
        self.assertNotIn("voice_transcript", main.store.get(untouched.id).result)

    def test_handshake_denial_remains_saved_after_finally_persists_empty_round(self):
        source = self.analysis()
        child = self.fork(source, True)
        error = InvalidStatus(Response(403, 'Forbidden', Headers(),
            b'{"error":"[resource_id=volc.speech.dialog] requested resource not granted"}'))
        provider = SimpleNamespace(connect=AsyncMock(side_effect=error), finish_session=AsyncMock(),
                                   finish_connection=AsyncMock(),close=AsyncMock())
        coach = SimpleNamespace(close=AsyncMock())
        with patch.object(main, 'RealtimeDialogClient',return_value=provider), \
             patch.object(main,'DialogueCoach',return_value=coach):
            with self.client.websocket_connect(f'/api/sessions/{child.id}/voice-qa') as websocket:
                event=websocket.receive_json()
                self.assertEqual(event['type'],'error')
                self.assertIn('未获授权',event['message'])
        saved=main.store.get(child.id)
        self.assertEqual(saved.round_state,'interrupted')
        self.assertIn('HTTP 403',saved.result['_voice_error'])
        self.assertEqual(main.store.list_qa_records(child.id),[])
        self.assertEqual(saved.result['voice_interview']['main_questions_asked'],0)
        self.assertIn('未获授权',evaluation_archive.archive_path(saved).read_text())
        self.assertEqual(main.store.get(source.id).result,source.result)

    def test_provider_context_error_preserves_answer_and_marks_round_interrupted(self):
        source = self.analysis()
        child, untouched = self.fork(source, True), self.fork(source)
        prompts = []
        class Provider:
            def __init__(self, **kwargs):
                prompts.append(kwargs['system_prompt'])
                self.events = asyncio.Queue()
            async def connect(self): pass
            async def say_hello(self, text): pass
            async def speak_text(self, text):
                await self.events.put(dict(message_type='SERVER_ERROR', code=55000001,
                    payload_msg={'error': 'InvalidData:prompt too long: total=24830 > 12288 secret'}))
            async def send_audio(self, data):
                await self.events.put(dict(message_type='SERVER_FULL_RESPONSE', event=451,
                    payload_msg={'text': '我会用几组输入检查词法记号的顺序'}))
                await self.events.put(dict(message_type='SERVER_FULL_RESPONSE', event=459, payload_msg={}))
            async def receive(self): return await self.events.get()
            async def finish_session(self): pass
            async def finish_connection(self): pass
            async def close(self): pass
        coach = SimpleNamespace(respond=AsyncMock(return_value=CoachingReply(
            feedback='你提到了输入和顺序。', question='能举一个例子吗？', understanding='partial', support='hint')),
            close=AsyncMock())
        events = []
        with patch.object(main, 'RealtimeDialogClient', side_effect=Provider), \
             patch.object(main, 'DialogueCoach', return_value=coach):
            with self.client.websocket_connect(f'/api/sessions/{child.id}/voice-qa') as websocket:
                for _ in range(3): events.append(websocket.receive_json())
                websocket.send_bytes(b'synthetic-test-audio')
                for _ in range(12):
                    events.append(websocket.receive_json())
                    if events[-1]['type'] == 'error': break
        self.assertEqual(events[-1]['type'], 'error')
        self.assertIn('长度限制', events[-1]['message'])
        self.assertNotIn('secret', str(events))
        self.assertNotIn('done', [event['type'] for event in events])
        self.assertLess(len(prompts[0].encode('utf-8')), 1000)
        saved = main.store.get(child.id)
        self.assertEqual(saved.round_state, 'interrupted')
        self.assertIn('长度限制', saved.result['_voice_error'])
        self.assertEqual(len(main.store.list_qa_records(child.id)), 1)
        self.assertEqual([m['role'] for m in saved.result['voice_transcript']], ['teacher','student','teacher'])
        self.assertNotIn('final_assessment', saved.result)
        self.assertIn('长度限制', evaluation_archive.archive_path(saved).read_text())
        self.assertEqual(main.store.get(source.id).result, source.result)
        self.assertEqual(main.store.get(untouched.id).result, untouched.result)
        self.assertEqual(main.store.list_qa_records(untouched.id), [])


if __name__ == "__main__": unittest.main()
