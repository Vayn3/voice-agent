"""A disconnected browser or failed provider must release the voice session."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend.app import main
from backend.app.models import SystemConfigIn
from backend.app.services.realtime_dialog import DialogTranscript, DialogTurn


class VoiceDisconnectTests(unittest.IsolatedAsyncioTestCase):
    async def exercise(self, browser_disconnect):
        async def blocked():
            await asyncio.Event().wait()

        async def provider_failed():
            raise RuntimeError("provider disconnected")

        async def disconnected_browser():
            await asyncio.sleep(0)
            return {"type": "websocket.disconnect", "code": 1000}

        websocket = SimpleNamespace(
            accept=AsyncMock(), send_json=AsyncMock(), send_bytes=AsyncMock(), close=AsyncMock(),
            receive=AsyncMock(side_effect=disconnected_browser)
                    if browser_disconnect else AsyncMock(side_effect=blocked),
        )
        client = SimpleNamespace(
            connect=AsyncMock(), chat_text_query=AsyncMock(), send_audio=AsyncMock(),
            receive=AsyncMock(side_effect=blocked if browser_disconnect else provider_failed),
            finish_session=AsyncMock(), finish_connection=AsyncMock(), close=AsyncMock(),
        )
        session = SimpleNamespace(status="completed", result={"voice_qa_prompt": "test", "question_plan": []},
                                  student_user_id=None)
        transcript = DialogTranscript(turns=[DialogTurn(question="already asked", answer="already answered")])
        with patch.object(main.store, "get", return_value=session), \
             patch.object(main.store, "add_qa_record") as saved, \
             patch.object(main.config_store, "read_private", return_value=SystemConfigIn()), \
             patch.object(main, "RealtimeDialogClient", return_value=client), \
             patch.object(main, "DialogTranscript", return_value=transcript):
            await asyncio.wait_for(main.voice_qa_websocket(websocket, "test-session"), timeout=.5)
            saved.assert_called_once_with(report_id="test-session", question="already asked",
                                          answer="already answered", user_id=None)
        client.close.assert_awaited_once()
        websocket.close.assert_awaited_once()
        return websocket

    async def test_browser_disconnect_preserves_answers_and_closes_provider(self):
        await self.exercise(True)

    async def test_provider_failure_closes_browser_and_reports_error(self):
        websocket = await self.exercise(False)
        self.assertTrue(any(call.args[0].get("type") == "error" for call in websocket.send_json.call_args_list))
