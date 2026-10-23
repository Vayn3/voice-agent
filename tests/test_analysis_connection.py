import unittest

import httpx
from openai import APIConnectionError, APITimeoutError
from uvicorn import Config
from uvicorn.supervisors.watchfilesreload import FileFilter

from backend.app.services.dashscope_analyzer import analysis_error_message
from pathlib import Path


class AnalysisConnectionTests(unittest.TestCase):
    def test_tls_failure_explains_upload_was_received(self):
        request = httpx.Request("POST", "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions")
        error = APIConnectionError(request=request)
        error.__cause__ = httpx.ConnectError("[SSL: UNEXPECTED_EOF_WHILE_READING]", request=request)
        text = analysis_error_message(error)
        self.assertIn("文件已接收", text)
        self.assertIn("TLS握手失败", text)
        self.assertIn("代理", text)

    def test_timeout_is_distinct_from_tls_failure(self):
        error = APITimeoutError(request=httpx.Request("POST", "https://example.com"))
        text = analysis_error_message(error)
        self.assertIn("超时", text)
        self.assertNotIn("TLS握手失败", text)

    def test_runtime_python_files_are_excluded_from_reload(self):
        root = Path(__file__).resolve().parents[1]
        directories = [str(root / name) for name in ("data", "frontend", "output", "tmp", "logs", "tests", "scripts", "examples")]
        config = Config("backend.app.main:app", reload=True, reload_dirs=[str(root / "backend")], reload_excludes=directories)
        watch_filter = FileFilter(config)
        self.assertFalse(watch_filter(root / "data/uploads/submission/002.py"))
        self.assertFalse(watch_filter(root / "examples/compiler-lab1/test_scanners.py"))
        self.assertTrue(watch_filter(root / "backend/app/main.py"))
