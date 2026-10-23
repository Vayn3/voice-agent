import tempfile
import threading
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from backend.app.models import SystemConfigIn
from backend.app.services.dashscope_analyzer import REVIEW_WORKERS, analyze_report_file


class ParallelAnalysisTests(unittest.TestCase):
    def test_parallel_review_retains_every_file_in_order_and_reports_progress(self):
        # All workers must start together: a serial implementation cannot pass.
        barrier = threading.Barrier(REVIEW_WORKERS, timeout=3)
        lock = threading.Lock()
        active = 0
        maximum = 0
        reviewed_names = []
        events = []
        joint_prompt = []

        def completion(client, model, messages, validator, max_tokens):
            nonlocal active, maximum
            prompt = messages[-1]["content"]
            if "全部文件审查记录：" in prompt:
                joint_prompt.append(prompt)
                self.assertEqual(active, 0)
                return validator(dict(scoring_scope="测试作业", question_plan=[], stage_assessments=[]))
            with lock:
                active += 1
                maximum = max(maximum, active)
            barrier.wait()
            name = prompt.split("\n文件：", 1)[1].split("；块", 1)[0]
            with lock:
                reviewed_names.append(name)
                active -= 1
            return validator(dict(findings=[dict(evidence=[name])]))

        with tempfile.TemporaryDirectory() as root:
            manifest = []
            for index in range(REVIEW_WORKERS):
                path = Path(root) / f"unit{index}.c"
                path.write_text(f"int unit{index}(void) {{ return {index}; }}\n// TAIL_{index}", encoding="utf-8")
                manifest.append(dict(name=path.name, stored_path=str(path), kind="source"))
            with patch("backend.app.services.dashscope_analyzer._client", return_value=SimpleNamespace()), \
                 patch("backend.app.services.dashscope_analyzer._json_completion", side_effect=completion), \
                 patch("backend.app.services.dashscope_analyzer.validate_analysis", side_effect=lambda data, *args: data):
                result = analyze_report_file(file_path=Path(root), student_name="验收", course_name="测试",
                    assignment_name="测试", submission_files=manifest, config=SystemConfigIn(),
                    progress_callback=events.append)

        self.assertEqual(maximum, REVIEW_WORKERS)
        self.assertCountEqual(reviewed_names, [item["name"] for item in manifest])
        self.assertEqual([item["file"] for item in result["file_reviews"]], [item["name"] for item in manifest])
        self.assertEqual(len(result["file_coverage"]), REVIEW_WORKERS)
        for index in range(REVIEW_WORKERS):
            self.assertIn(f"TAIL_{index}", joint_prompt[0])
        reviewing = [event for event in events if event["phase"] == "reviewing"]
        self.assertEqual([event["completed_chunks"] for event in reviewing], list(range(REVIEW_WORKERS + 1)))
        self.assertEqual(events[-1]["phase"], "synthesizing")
        self.assertEqual(events[-1]["completed_files"], REVIEW_WORKERS)
        self.assertEqual(result["_meta"]["review_workers"], REVIEW_WORKERS)

    def test_failed_review_never_produces_partial_overall_assessment(self):
        phases = []
        calls = []

        def completion(client, model, messages, validator, max_tokens):
            calls.append(messages[-1]["content"])
            raise RuntimeError("模型服务超时")

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "source.c"
            path.write_text("int main() {}", encoding="utf-8")
            with patch("backend.app.services.dashscope_analyzer._client", return_value=SimpleNamespace()), \
                 patch("backend.app.services.dashscope_analyzer._json_completion", side_effect=completion):
                with self.assertRaisesRegex(RuntimeError, "模型服务超时"):
                    analyze_report_file(file_path=path, student_name="验收", course_name="测试", assignment_name="测试",
                                        config=SystemConfigIn(), progress_callback=lambda data: phases.append(data["phase"]))
        self.assertNotIn("synthesizing", phases)
        self.assertTrue(all("全部文件审查记录：" not in call for call in calls))


if __name__ == "__main__":
    unittest.main()
