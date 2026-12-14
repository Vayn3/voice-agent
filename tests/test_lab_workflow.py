from __future__ import annotations

import asyncio
import copy
import io
import json
import tempfile
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import UploadFile
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.app import database, main
import backend.app.store as store_module
from backend.app.course_catalog import seed_courses
from backend.app.models import AnalysisStatus, ReportSession, SystemConfigIn
from backend.app.services.assessment import finalize_assessment, validate_analysis
from backend.app.services.dashscope_analyzer import _json_completion, analyze_report_file, source_chunks, summarize_voice_qa
from backend.app.services.prompt_templates import complete_question_plan
from backend.app.services.submission_files import SubmissionError, collect_submission, decode_source
from backend.app.services.wellbeing_demo import CaseSignals, TOPICS, WellbeingInterview

ROOT = Path(__file__).resolve().parents[1]
CATALOG = json.loads((ROOT / "data/courses/compiler-2026.json").read_text(encoding="utf-8"))
SPEC = json.loads((ROOT / "tests/fixtures/compiler-v1.json").read_text(encoding="utf-8"))


def analysis_fixture(stage_id="lab1", spec=None):
    spec = spec or SPEC
    stages = [s for s in spec["stages"] if stage_id == "all" or s["id"] == stage_id]
    return dict(report_brief=dict(topic="测试", core_claims=[], methods_or_evidence=[]),
                stage_assessments=[dict(stage_id=s["id"], stage_name=s["name"], conclusion="有待答辩核实",
                    tasks=[dict(task_id=t["id"], status="partial", score=80, implementation_details="见源文件的实现",
                        evidence=["compiler.c:L1"], strengths=["实现框架"], weaknesses=["测试不足"], verification_questions=["如何测试？"])
                        for t in s["tasks"]]) for s in stages],
                question_plan=[dict(id=f"q_{s['id']}", stage_id=s["id"], category="implementation", required=True,
                    priority="high", focus="代码理解", question="解释自己的代码和测试？") for s in stages], teacher_attention=[])


def assessment_fixture(plan, record_id="r1"):
    return dict(summary="测试总结", strengths=["结构明确"], weaknesses=["测试不足"], improvements=["补充边界测试"],
                familiarity="基本熟悉", familiarity_rationale="能解释部分实现",
                assignment=dict(score=80, rationale="任务完成情况", evidence=["compiler.c:L1"]),
                oral_defense=dict(score=70, rationale="解释了实现", evidence=[record_id]),
                reflection=dict(score=90, rationale="反思具体", evidence=[record_id]),
                question_coverage=[dict(question_id=q["id"], answered=True, record_ids=[record_id]) for q in plan])


class UploadTests(unittest.TestCase):
    def collect(self, files):
        with tempfile.TemporaryDirectory() as root:
            return asyncio.run(collect_submission(files, Path(root) / "submission"))[1]

    def test_compiler_sources_and_gb18030(self):
        manifest = self.collect([UploadFile(filename=n, file=io.BytesIO("//中文\nint main(){}".encode("gb18030")))
                                 for n in ["compiler.c", "def.h", "lex.l", "parser.y", "parser.g4", "Makefile"]])
        self.assertEqual(len(manifest), 6)
        self.assertTrue(all(m["sha256"] for m in manifest))
        self.assertIn("中文", decode_source("中文".encode("gb18030"), "lex.l"))

    def test_zip_preserves_directories_and_reports_binary_artifacts(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("phase1/lex.l", "%%\n[a-z]+ return ID;\n%%")
            archive.writestr("phase2/parser.y", "expr: ID;")
            archive.writestr("report.md", "报告")
            archive.writestr("compiler.exe", b"MZ\0test")
        manifest = self.collect([UploadFile(filename="project.zip", file=io.BytesIO(data.getvalue()))])
        self.assertEqual(manifest[0]["name"], "project.zip/phase1/lex.l")
        self.assertEqual(manifest[-1]["kind"], "excluded")

    def test_finder_zip_ignores_appledouble_and_keeps_original_readme_and_source(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            archive.writestr("__MACOSX/σæ¿σÑòΘ╛Ö-labs/labs/._README.md", b"\x00\x05\x16\x07binary metadata")
            archive.writestr("labs/._lex.l", b"\x00\x05\x16\x07binary metadata")
            archive.writestr("labs/.DS_Store", b"\x00\x00Finder metadata")
            archive.writestr("labs/README.md", "学生自己编写的正文\nREADME_TAIL")
            archive.writestr("labs/lex.l", "%%\n[a-z]+ return ID;\n%%\nSOURCE_TAIL")
            archive.writestr("labs/.hidden.md", "真正的隐藏文本仍要分析")
        with tempfile.TemporaryDirectory() as root:
            _, manifest = asyncio.run(collect_submission([UploadFile(filename="周奕龙-labs.zip", file=io.BytesIO(data.getvalue()))],Path(root)/"submission"))
            self.assertEqual([Path(item['name']).name for item in manifest],['README.md','lex.l','.hidden.md'])
            self.assertIn('README_TAIL',Path(manifest[0]['stored_path']).read_text())
            self.assertIn('SOURCE_TAIL',Path(manifest[1]['stored_path']).read_text())

    def test_metadata_does_not_consume_real_file_quota(self):
        data = io.BytesIO()
        with zipfile.ZipFile(data, "w") as archive:
            for index in range(150):
                archive.writestr(f"labs/source{index}.c", f"int value{index};")
                archive.writestr(f"__MACOSX/labs/._source{index}.c", b"\x00metadata")
        manifest = self.collect([UploadFile(filename='mac.zip',file=io.BytesIO(data.getvalue()))])
        self.assertEqual(len(manifest),150)
        self.assertTrue(all(item['kind']=='source' for item in manifest))

    def test_metadata_only_archive_still_requires_real_material_and_does_not_bypass_path_checks(self):
        for name, error in [("__MACOSX/labs/._README.md", "没有可分析"),
                            ("__MACOSX/../._README.md", "不安全路径")]:
            data = io.BytesIO()
            with zipfile.ZipFile(data, 'w') as archive: archive.writestr(name,b'\x00metadata')
            with self.assertRaisesRegex(SubmissionError,error):
                self.collect([UploadFile(filename='meta.zip',file=io.BytesIO(data.getvalue()))])

    def test_direct_metadata_upload_is_ignored_but_binary_real_source_still_rejected(self):
        manifest = self.collect([UploadFile(filename='._README.md',file=io.BytesIO(b'\x00metadata')),
                                 UploadFile(filename='.DS_Store',file=io.BytesIO(b'\x00Finder')),
                                 UploadFile(filename='README.md',file=io.BytesIO(b'real report'))])
        self.assertEqual([item['name'] for item in manifest],['README.md'])
        data=io.BytesIO()
        with zipfile.ZipFile(data,'w') as archive: archive.writestr('labs/main.c',b'\x00corrupt source')
        with self.assertRaisesRegex(SubmissionError,'二进制'):
            self.collect([UploadFile(filename='source.zip',file=io.BytesIO(data.getvalue()))])

    def test_zip_traversal_rejected(self):
        for name in ["../bad.c", "C:/bad.c", "/bad.c", "..\\bad.c"]:
            data = io.BytesIO()
            with zipfile.ZipFile(data, "w") as archive:
                archive.writestr(name, "bad")
            with self.assertRaises(SubmissionError):
                self.collect([UploadFile(filename="bad.zip", file=io.BytesIO(data.getvalue()))])

    def test_binary_disguised_as_code_and_empty_rejected(self):
        for data in [b"\0binary", b""]:
            with self.assertRaises(SubmissionError):
                self.collect([UploadFile(filename="main.c", file=io.BytesIO(data))])

    def test_duplicate_names_rejected(self):
        with self.assertRaises(SubmissionError):
            self.collect([UploadFile(filename="a.c", file=io.BytesIO(b"a")), UploadFile(filename="a.c", file=io.BytesIO(b"b"))])

    def test_long_source_tail_is_included(self):
        content = "long=" + "x" * 60_000 + "\nTAIL_REQUIREMENT_MARKER\n"
        chunks = source_chunks(content)
        self.assertGreater(len(chunks), 2)
        self.assertIn("TAIL_REQUIREMENT_MARKER", chunks[-1])
        self.assertEqual(sum(c.count("x") for c in chunks), 60_000)


class AssessmentTests(unittest.TestCase):
    def test_qwen_document_and_code_requests_enable_json_mode(self):
        for model in ["qwen-long", "qwen3.7-plus"]:
            with self.subTest(model=model):
                calls = []
                def create(**kwargs):
                    calls.append(kwargs)
                    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content='{"ok":true}'), finish_reason="stop")])
                client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
                self.assertEqual(_json_completion(client, model, [{"role":"user","content":"返回JSON"}], lambda d: d), {"ok":True})
                self.assertEqual(calls[0]["response_format"], {"type":"json_object"})
                if model == "qwen3.7-plus":
                    self.assertFalse(calls[0]["extra_body"]["enable_thinking"])

    def test_missing_stage_questions_are_added_without_changing_task_scores(self):
        data = analysis_fixture("all")
        data["question_plan"] = data["question_plan"][:1]
        result = validate_analysis(data, SPEC, "all")
        self.assertEqual({q["stage_id"] for q in result["question_plan"] if q["required"]},
                         {stage["id"] for stage in SPEC["stages"]})
        self.assertEqual(len(result["question_plan"]), 7)
        self.assertEqual(result["preliminary_assignment_score"], 80)
        self.assertEqual(result["question_plan"][1]["question"], "如何测试？")

    def test_unimplemented_stage_question_checks_scope_and_does_not_invent_completion(self):
        data = analysis_fixture("all")
        data["question_plan"] = data["question_plan"][:1]
        for task in data["stage_assessments"][2]["tasks"]:
            task.update(status="missing", score=100, evidence=[])
        result = validate_analysis(data, SPEC, "all")
        question = next(q for q in result["question_plan"] if q["stage_id"] == "lab3")
        self.assertIn("尚未找到", question["question"])
        self.assertIn("如果尚未完成", question["question"])
        self.assertEqual(result["stage_assessments"][2]["completion_score"], 0)

    def test_added_stage_question_remains_required_for_final_grading(self):
        data = analysis_fixture("all")
        data["question_plan"] = data["question_plan"][:1]
        plan = complete_question_plan(validate_analysis(data, SPEC, "all")["question_plan"])
        assessment = assessment_fixture(plan)
        records = [dict(id=f"r{i}", question=q["question"], answer="回答") for i, q in enumerate(plan)]
        for i, coverage in enumerate(assessment["question_coverage"]):
            coverage["record_ids"] = [f"r{i}"]
            if coverage["question_id"] == "required_lab3":
                coverage.update(answered=False, record_ids=[])
        result = finalize_assessment(assessment, plan, records, "全部阶段")
        self.assertIsNone(result["final_score"])
        self.assertIn("required_lab3", result["missing_required_questions"])

    def test_nested_verification_question_objects_are_normalized_for_all_stages(self):
        data = analysis_fixture("all")
        task = data["stage_assessments"][1]["tasks"][0]
        task["verification_questions"] = ["原有字符串问题？", dict(id="q_lab2_parser_implementation",
            question="  解释parser.y中的语义动作？  ", sufficient_answer_criteria=["结合AST代码回答"])]
        original = copy.deepcopy(data)
        result = validate_analysis(data, SPEC, "all")
        self.assertEqual(result["stage_assessments"][1]["tasks"][0]["verification_questions"],
                         ["原有字符串问题？", "解释parser.y中的语义动作？"])
        self.assertEqual(data, original)
        self.assertEqual(len(result["stage_assessments"]), 7)

    def test_unrecognized_question_objects_still_require_repair(self):
        for bad in [dict(id="no-question"), dict(question=" "), dict(question=123)]:
            with self.subTest(bad=bad):
                data = analysis_fixture()
                data["stage_assessments"][0]["tasks"][0]["verification_questions"] = [bad]
                with self.assertRaises(ValueError):
                    validate_analysis(data, SPEC, "lab1")

    def test_question_normalization_does_not_bypass_stage_or_evidence_checks(self):
        for missing in ["stage", "task", "evidence"]:
            with self.subTest(missing=missing):
                data = analysis_fixture("all")
                data["stage_assessments"][1]["tasks"][0]["verification_questions"] = [dict(question="解释实现？")]
                if missing == "stage":
                    data["stage_assessments"].pop()
                elif missing == "task":
                    data["stage_assessments"][-1]["tasks"].pop()
                else:
                    data["stage_assessments"][1]["tasks"][0]["evidence"] = []
                with self.assertRaises(ValueError):
                    validate_analysis(data, SPEC, "all")

    def test_unknown_record_id_requires_output_repair(self):
        plan = complete_question_plan(validate_analysis(analysis_fixture(), SPEC, "lab1")["question_plan"])
        records = [dict(id="actual-record", question="问题", answer="回答")]
        data = assessment_fixture(plan, record_id="invented-record")
        with self.assertRaisesRegex(ValueError, "不存在的问答记录ID"):
            finalize_assessment(data, plan, records, "实验1")

    def test_all_seven_stages_and_optional_score_exclusion(self):
        data = analysis_fixture("all")
        for s in data["stage_assessments"]:
            for t in s["tasks"]:
                if t["task_id"] in {"design1-extensions", "design3-optimization"}:
                    t.update(status="missing", score=0)
        result = validate_analysis(data, SPEC, "all")
        self.assertEqual(len(result["stage_assessments"]), 7)
        self.assertEqual(result["preliminary_assignment_score"], 80)

    def test_missing_stage_or_task_rejected(self):
        data = analysis_fixture("all")
        data["stage_assessments"].pop()
        with self.assertRaises(ValueError):
            validate_analysis(data, SPEC, "all")
        data = analysis_fixture()
        data["stage_assessments"][0]["tasks"].pop()
        with self.assertRaises(ValueError):
            validate_analysis(data, SPEC, "lab1")

    def test_reflection_questions_always_required(self):
        plan = complete_question_plan(validate_analysis(analysis_fixture(), SPEC, "lab1")["question_plan"])
        self.assertTrue({"learning", "ai_experience", "course_feeling", "course_suggestions"}.issubset({q["category"] for q in plan}))
        self.assertTrue(all(q["required"] for q in plan))

    def test_weighted_final_score_and_missing_answer_gate(self):
        plan = complete_question_plan(validate_analysis(analysis_fixture(), SPEC, "lab1")["question_plan"])
        data = assessment_fixture(plan)
        records = [dict(id=f"r{i}", question=q["question"], answer="回答") for i, q in enumerate(plan)]
        for i, coverage in enumerate(data["question_coverage"]):
            coverage["record_ids"] = [f"r{i}"]
        result = finalize_assessment(data, plan, records, "实验1")
        self.assertEqual(result["final_score"], 78)
        data["question_coverage"][-1]["record_ids"] = []
        result = finalize_assessment(data, plan, records, "实验1")
        self.assertIsNone(result["final_score"])
        self.assertEqual(result["status"], "insufficient_qa")

    def test_one_record_cannot_cover_all_required_questions(self):
        plan = complete_question_plan(validate_analysis(analysis_fixture(), SPEC, "lab1")["question_plan"])
        result = finalize_assessment(assessment_fixture(plan), plan,
                                     [dict(id="r1", question="一个问题", answer="一个回答")], "实验1")
        self.assertIsNone(result["final_score"])

    def test_invalid_json_fails_instead_of_becoming_voice_prompt(self):
        create = lambda **kwargs: SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content="not JSON"), finish_reason="stop")])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with self.assertRaises(RuntimeError):
            _json_completion(client, "test", [], lambda d: d)

    def test_whole_source_review_calls_and_chunk_evidence(self):
        responses = []
        messages = []
        def create(**kwargs):
            messages.append(kwargs["messages"])
            value = responses.pop(0)
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(value)), finish_reason="stop")])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "compiler.c"
            content = "x" * 55_000 + "\nTAIL_MARKER"
            path.write_bytes(content.encode("utf-8"))
            responses.extend([dict(findings=[], dependencies=[], uncertainties=[])] * len(source_chunks(content)))
            responses.append(analysis_fixture())
            with patch("backend.app.services.dashscope_analyzer._client", return_value=client):
                result = analyze_report_file(file_path=path, student_name="验收", course_name="编译", assignment_name="实验",
                    config=SystemConfigIn(), assignment_spec=SPEC, stage_id="lab1")
            self.assertEqual(result["_meta"]["source_characters"], len(content))
            self.assertTrue(any("TAIL_MARKER" in m[-1]["content"] for m in messages[:-1]))
            self.assertIn("TAIL_MARKER", messages[-1][-1]["content"])
            self.assertGreater(result["_meta"]["joint_source_characters"], len(content))
            self.assertEqual(result["file_coverage"][0]["chunks"], len(source_chunks(content)))

    def test_legacy_summary_recovers_original_material_and_preserves_questions(self):
        plan = [dict(id="old_q", question="原来的问题", required=True)]
        records = [dict(id="r1", question="原来的问题", answer="回答")]
        data = assessment_fixture(plan)
        captured = []
        def create(**kwargs):
            captured.append(kwargs["messages"][-1]["content"])
            return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(data)), finish_reason="stop")])
        client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)))
        recovered = dict(file_reviews=[dict(evidence="FULL_ORIGINAL_DOCUMENT")], file_coverage=[], report_brief={})
        with patch("backend.app.services.dashscope_analyzer.analyze_report_file", return_value=recovered) as recovery, \
             patch("backend.app.services.dashscope_analyzer._client", return_value=client):
            result = summarize_voice_qa(file_path=Path("old.pdf"), student_name="验收", course_name="旧课程",
                    assignment_name="报告", report_analysis=dict(question_plan=plan), qa_records=records, config=SystemConfigIn())
        recovery.assert_called_once()
        self.assertIn("FULL_ORIGINAL_DOCUMENT", captured[0])
        self.assertEqual(result["question_coverage"][0]["question_id"], "old_q")


class WellbeingInterviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_uses_already_shared_impact_to_skip_the_question(self):
        interview = WellbeingInterview(SystemConfigIn())
        sleep = CaseSignals(observations={"sleep": {"quote": "最近都睡不好", "state": "affected"}}, safety="routine")
        fabricated = CaseSignals(observations={"study": {"quote": "编造的学习影响", "state": "affected"}}, safety="routine")
        with patch("backend.app.services.wellbeing_demo._read_signals", side_effect=[sleep, fabricated, *[fabricated] * 3]):
            reply = await interview.answer_interactively("考试压力让我最近都睡不好")
            self.assertTrue(reply.startswith("睡不好确实挺累的"))
            self.assertTrue(reply.endswith(TOPICS["mood"][1]))
            for topic in ("study", "coping", "support"):
                self.assertTrue((await interview.answer_interactively("我想跳过")).endswith(TOPICS[topic][1]))
            self.assertIsNone(await interview.answer_interactively("我想跳过"))
        self.assertEqual(interview.questions_asked, 5)
        self.assertIn("学校心理咨询中心", interview.closing_feedback)
        self.assertIn("你不用一个人扛", interview.closing_feedback)
        self.assertNotIn(interview.report["conclusion"], interview.closing_feedback)
        self.assertNotIn(interview.report["next_step"], interview.closing_feedback)
        self.assertEqual(interview.report["observations"][2]["quote"], "最近都睡不好")
        self.assertIsNone(interview.report["observations"][3]["quote"])

    async def test_evening_mood_alone_does_not_skip_the_sleep_question(self):
        interview = WellbeingInterview(SystemConfigIn())
        evidence = {"quote": "晚上经常感到紧张", "state": "affected"}
        stress = CaseSignals(observations={}, safety="routine")
        mood = CaseSignals(observations={"mood": evidence, "sleep": evidence}, safety="routine")
        with patch("backend.app.services.wellbeing_demo._read_signals", side_effect=[stress, mood]):
            self.assertTrue((await interview.answer_interactively("期末作业比较多")).endswith(TOPICS["mood"][1]))
            self.assertTrue((await interview.answer_interactively("我晚上经常感到紧张")).endswith(TOPICS["sleep"][1]))

    async def test_immediate_safety_signal_ends_the_exercise_with_urgent_support(self):
        interview = WellbeingInterview(SystemConfigIn())
        signals = CaseSignals(observations={}, safety="urgent")
        with patch("backend.app.services.wellbeing_demo._read_signals", return_value=signals):
            self.assertIsNone(await interview.answer_interactively("案例人物需要立即帮助"))
        self.assertEqual(interview.questions_asked, 1)
        self.assertIn("立即联系当地紧急服务", interview.closing_feedback)


class DatabaseAPITests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.engine = create_engine("sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool)
        database.Base.metadata.create_all(self.engine)
        factory = sessionmaker(bind=self.engine, expire_on_commit=False)
        self.patches = [patch.object(database, "SessionLocal", factory), patch.object(store_module, "SessionLocal", factory),
                        patch.object(main, "init_database", lambda: None), patch.object(main, "UPLOAD_DIR", Path(self.temp.name)),
                        patch.object(main.config_store, "require_private", return_value=SystemConfigIn(dashscope_api_key="test-only")),
                        patch.object(main, "refine_report_plan", side_effect=lambda analysis, config: analysis),
                        patch.object(main, "analyze_report_file", side_effect=lambda **kwargs: validate_analysis(analysis_fixture(kwargs['stage_id'], CATALOG['assignment_spec']), CATALOG['assignment_spec'], kwargs['stage_id']))]
        for p in self.patches:
            p.start()
        database._seed_default_users()
        seed_courses()
        self.factory = factory
        self.client = TestClient(main.app)

    def tearDown(self):
        for p in reversed(self.patches):
            p.stop()
        self.engine.dispose()
        self.temp.cleanup()

    def test_catalog_reproducible_idempotent_and_visible_to_teacher(self):
        seed_courses()
        with self.factory() as db:
            rows = {row.id: row for row in db.scalars(select(database.CourseRow))}
            self.assertEqual(set(rows), {"COMP2026", "PSY2026"})
            self.assertEqual(rows["COMP2026"].teacher_name, "胡雯蔷")
        teacher = self.client.post("/api/auth/login", json=dict(username="teacher", password="teacher123")).json()
        result = self.client.get("/api/courses", params=dict(teacher_user_id=teacher["id"])).json()
        courses = {course["id"]: course for course in result}
        self.assertEqual(courses["COMP2026"]["name"], "编译技术实验")
        self.assertEqual(len(courses["COMP2026"]["assignment_spec"]["stages"]), 4)
        self.assertEqual(courses["COMP2026"]["assignment_spec"]["semantic_error_minimum"], 15)
        self.assertEqual(courses["PSY2026"]["name"], "大学生心理教育课")

    def test_wellbeing_voice_route_is_specific_to_the_course(self):
        with self.client.websocket_connect("/api/courses/COMP2026/wellbeing-demo/voice-qa") as websocket:
            self.assertEqual(websocket.receive_json()["type"], "error")
        self.assertEqual(self.client.get("/api/courses/PSY2026/sessions").json(), [])
        self.assertEqual(self.client.post("/api/courses/PSY2026/sessions", data={"student_name": "验收"}).status_code, 400)

    def test_multifile_api_preserves_stage_history_and_hides_local_paths(self):
        student = self.client.post("/api/auth/login", json=dict(username="student", password="student123")).json()
        for stage in ["lab1", "lab2", "lab1"]:
            response = self.client.post("/api/courses/COMP2026/sessions",
                data=dict(student_name="验收学生", student_user_id=student["id"], stage_id=stage),
                files=[("submission_files", ("lex.l", b"%%\n[a-z]+ return ID;\n%%", "text/plain")),
                       ("submission_files", ("main.c", b"int main(){}", "text/plain"))])
            self.assertEqual(response.status_code, 200, response.text)
            session = response.json()["session"]
            self.assertEqual(session["stage_id"], "all")
            self.assertNotIn("stored_path", session["submission_files"][0])
        history = self.client.get(f"/api/students/{student['id']}/courses").json()[0]
        self.assertEqual(len(history["submissions"]), 3)
        self.assertEqual(len(self.client.get("/api/courses/COMP2026").json()["submissions"]), 1)

    def test_bad_stage_and_no_files_rejected(self):
        result = self.client.post("/api/courses/COMP2026/sessions", data=dict(student_name="test", stage_id="bad"))
        self.assertEqual(result.status_code, 400)

    def test_large_analysis_json_is_never_in_the_database_sort(self):
        student = self.client.post("/api/auth/login", json=dict(username="student", password="student123")).json()
        store_module.store.enroll_course("COMP2026", student["id"], "验收学生")
        for index in range(2):
            store_module.store.add(ReportSession(id=f"large-result-{index}", course_id="COMP2026",
                student_user_id=student["id"], student_name="验收学生", course_name="编译技术实验",
                assignment_name="测试", original_filename="project.zip", stored_path=Path(self.temp.name) / "manifest.json",
                created_at=datetime(2026, 1, 1) + timedelta(days=index), status=AnalysisStatus.completed,
                result={"large_evidence": "编译器源码审查记录" * 50_000}))

        statements = []
        def capture(connection, cursor, statement, parameters, context, executemany):
            statements.append(statement)
        event.listen(self.engine, "before_cursor_execute", capture)
        try:
            self.assertEqual([row.id for row in store_module.store.list()], ["large-result-1", "large-result-0"])
            self.assertEqual(store_module.store.latest_for_student_course(student["id"], "COMP2026").id, "large-result-1")
            response = self.client.get(f"/api/students/{student['id']}/courses")
            self.assertEqual(response.status_code, 200, response.text)
            history = response.json()[0]
            self.assertEqual(history["latest_submission"]["id"], "large-result-1")
            self.assertEqual([row["id"] for row in history["submissions"]], ["large-result-1", "large-result-0"])
            self.assertEqual(self.client.get("/api/courses").status_code, 200)
            self.assertEqual(self.client.get("/api/courses/COMP2026/sessions").json()[0]["id"], "large-result-1")
            self.assertEqual(self.client.get("/api/sessions/large-result-1").json()["result"]["large_evidence"],
                             "编译器源码审查记录" * 50_000)
        finally:
            event.remove(self.engine, "before_cursor_execute", capture)
        ordered = [statement for statement in statements if "FROM reports" in statement and "ORDER BY" in statement]
        self.assertTrue(ordered)
        self.assertTrue(all(statement.lstrip().startswith("SELECT reports.id \n") for statement in ordered), ordered)
        self.assertTrue(all("reports.result" not in statement for statement in ordered), ordered)

    def test_summary_score_is_saved_and_returned(self):
        response = self.client.post("/api/courses/COMP2026/sessions", data=dict(student_name="验收", stage_id="lab1"),
                files={"report_file": ("legacy.c", b"int main(){}", "text/plain")})
        self.assertEqual(response.status_code, 200)
        sid = response.json()["session"]["id"]
        analysis = self.client.get(f"/api/sessions/{sid}").json()["result"]
        from backend.app.services.classroom_bank import with_classroom_question
        analysis = with_classroom_question(analysis)
        plan = analysis["question_plan"]
        old_record = self.client.post(f"/api/sessions/{sid}/qa-records", json=dict(question="旧题单的困难问题", answer="我不会")).json()
        records = [self.client.post(f"/api/sessions/{sid}/qa-records", json=dict(question=q["question"], answer="具体实现回答")).json() for q in plan]
        events=[dict(record_id=r['id'],question_id=q['id'],category=q['category'],kind='main',answer=r['answer']) for q,r in zip(plan,records)]
        reflection_record=self.client.post(f"/api/sessions/{sid}/qa-records",json=dict(question=plan[-1]['reflection_follow_up'],answer='我对照课件自己写，借助AI时先用小样例核对，再修改建议')).json()
        events.append(dict(record_id=reflection_record['id'],question_id=plan[-1]['id'],category='ai_experience',kind='dialogue',assistance='none',answer=reflection_record['answer']))
        records.append(reflection_record)
        analysis['interview_evidence']=events
        main.store.update_result(sid, dict(analysis, voice_interview=dict(plan_version=CATALOG['assignment_spec']['interview']['plan_version'], record_ids=[r["id"] for r in records])))
        data = assessment_fixture(plan, records[0]["id"])
        for item, record in zip(data["question_coverage"], records):
            item["record_ids"] = [record["id"]]
        data['question_coverage'][-1]['record_ids'].append(reflection_record['id'])
        for component in ["theory", "code_familiarity", "reflection"]:
            category = dict(reflection='ai_experience',code_familiarity='implementation',theory='theory')[component]
            record = next(r for event,r in zip(events,records) if event['category']==category)
            data[component] = dict(score=80, rationale="实际答辩证据", evidence=[record["id"]])
        assessment = finalize_assessment(data, plan, records, "当前提交", analysis=analysis)
        with patch.object(main, "summarize_voice_qa", return_value=assessment) as summarizer:
            result = self.client.post(f"/api/sessions/{sid}/voice-qa-summary")
        self.assertEqual({record['id'] for record in summarizer.call_args.kwargs['qa_records']},{record['id'] for record in records})
        self.assertEqual(result.status_code, 200, result.text)
        self.assertNotIn(old_record['id'],{record['id'] for record in result.json()['qa_records']})
        self.assertIn(old_record['id'],{record['id'] for record in self.client.get(f"/api/sessions/{sid}/qa-records").json()})
        self.assertEqual(result.json()["session"]["final_score"], 95)
        self.assertEqual(self.client.get(f"/api/sessions/{sid}").json()["result"]["final_assessment"]["final_score"], 95)
        result = self.client.post("/api/courses/COMP2026/sessions", data=dict(student_name="test", stage_id="lab1"))
        self.assertEqual(result.status_code, 400)


if __name__ == "__main__":
    unittest.main()
