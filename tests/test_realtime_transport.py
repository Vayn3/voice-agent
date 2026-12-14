import os
import gzip
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response
from websockets.datastructures import Headers

from backend.app.services import realtime_dialog as dialog
from backend.app.models import SystemConfigIn


class RealtimeTransportTests(unittest.IsolatedAsyncioTestCase):
    async def test_full_report_plan_does_not_expand_controlled_wire_system_role(self):
        plan = [dict(id=f'q{i}', question='报告中这个设计如何验证？', options=['输入样例', '结果核对'],
                     report_context={'implementation_details': 'private-report-fact' * 500},
                     answer_criteria='private-answer-key') for i in range(24)]
        prompt = dialog.build_realtime_system_prompt('private-review' * 10_000, plan, controlled=True)
        self.assertEqual(prompt, dialog.build_realtime_system_prompt('', [], controlled=True))
        self.assertLess(len(prompt.encode('utf-8')), 1000)
        client = dialog.RealtimeDialogClient(system_prompt=prompt, config=SystemConfigIn())
        client.ws = SimpleNamespace(send=AsyncMock(), recv=AsyncMock(return_value=b'ack'))
        with patch.object(dialog, 'parse_response', return_value={'message_type': 'SERVER_FULL_RESPONSE'}):
            await client.start_session()
        packet = bytes(client.ws.send.call_args.args[0])
        self.assertEqual(int.from_bytes(packet[4:8], 'big'), 100)
        sid_length = int.from_bytes(packet[8:12], 'big')
        offset = 12 + sid_length
        payload_length = int.from_bytes(packet[offset:offset+4], 'big')
        payload = json.loads(gzip.decompress(packet[offset+4:offset+4+payload_length]))
        self.assertEqual(payload['dialog']['system_role'], prompt)
        self.assertEqual(payload['asr']['extra']['end_smooth_window_ms'],4000)
        self.assertTrue(payload['asr']['extra']['enable_custom_vad'])
        self.assertNotIn('private-', json.dumps(payload))
        self.assertEqual(len(plan), 24)
        self.assertIn('private-report-fact', plan[0]['report_context']['implementation_details'])

    def test_thinking_requests_are_not_mistaken_for_complete_answers(self):
        for text in ['嗯，','让我想一下。','我再想想','稍等我想一下','嗯，我想想','请给我一点时间','等我一下','我还在思考']:
            self.assertTrue(dialog.is_thinking_pause(text),text)
        for text in ['我不知道','我想一下，应该先进行词法分析，因为要识别记号','我选第一项','符号表保存变量信息']:
            self.assertFalse(dialog.is_thinking_pause(text),text)

    async def test_utf8_budget_blocks_network_and_serialization_before_send(self):
        client = dialog.RealtimeDialogClient(system_prompt='中' * (dialog.MAX_SYSTEM_ROLE_BYTES // 3 + 1), config=SystemConfigIn())
        with patch.object(dialog, '_connect_websocket', new_callable=AsyncMock) as connect:
            with self.assertRaisesRegex(dialog.RealtimeConfigError, '过长'):
                await client.connect()
            connect.assert_not_awaited()
        client.ws = SimpleNamespace(send=AsyncMock())
        with self.assertRaisesRegex(dialog.RealtimeConfigError, '过长'):
            await client.start_session()
        client.ws.send.assert_not_awaited()

    def test_legacy_prompt_excludes_repeated_report_evidence_and_answer_keys(self):
        prompt = dialog.build_realtime_system_prompt('课程提示。已审查证据供核实使用：private-review',
            [dict(id='q1', question='你如何验证自己的设计？', report_context={'text': 'private-context'},
                  correct_option='private-answer', guidance_choices=['private-guidance'])])
        self.assertIn('你如何验证自己的设计', prompt)
        self.assertNotIn('private-', prompt)

    def test_context_error_is_readable_and_does_not_claim_credentials_are_wrong(self):
        response = dict(message_type='SERVER_ERROR', code=55000001,
            payload_msg={'error': 'sami error: InvalidData:prompt too long: total=24830 > 12288 secret'})
        message = dialog.provider_error_message(response)
        self.assertIn('长度限制', message)
        self.assertIn('无需重新上传或分析', message)
        self.assertNotIn('secret', message)
        self.assertNotIn('API Key', message)
        with self.assertRaisesRegex(dialog.RealtimeConfigError, '长度限制'):
            dialog.RealtimeDialogClient._ensure_success(response, '会话初始化')

    async def test_system_proxy_is_used_and_direct_can_be_selected_explicitly(self):
        for mode, expected in [("auto", True), ("direct", None), ("http://127.0.0.1:7897", "http://127.0.0.1:7897")]:
            with self.subTest(mode=mode):
                connect = AsyncMock(return_value="connected")
                with patch.dict(os.environ, {"VOLC_REALTIME_PROXY": mode}), \
                     patch.object(dialog.websockets, "connect", connect), \
                     patch.object(dialog.inspect, "signature", return_value=type("Signature", (), {"parameters": {"additional_headers": None, "proxy": None}})()):
                    self.assertEqual(await dialog._connect_websocket("wss://example.test", {"X-Api-Key": "test"}), "connected")
                options = connect.call_args.kwargs
                self.assertEqual(options["proxy"], expected)
                self.assertEqual(options["additional_headers"], {"X-Api-Key": "test"})
                self.assertIsNone(options["compression"])
                self.assertEqual(options["open_timeout"], 12)

    def test_network_errors_describe_connection_stage_without_exposing_details(self):
        self.assertIn("超时", dialog.realtime_error_message(TimeoutError()))
        self.assertIn("HTTPS", dialog.realtime_error_message(RuntimeError("SSL handshake failed")))
        self.assertNotIn("secret", dialog.realtime_error_message(RuntimeError("proxy secret")))

    def test_resource_denied_is_distinguished_from_generic_disconnect_and_secrets_are_not_echoed(self):
        error = InvalidStatus(Response(403, 'Forbidden', Headers(),
            b'{"error":"[resource_id=volc.speech.dialog] requested resource not granted", "key":"secret-value"}'))
        message = dialog.realtime_error_message(error)
        self.assertIn('HTTP 403',message)
        self.assertIn('未获授权',message)
        self.assertIn('所属项目',message)
        self.assertNotIn('secret-value',message)
        for status in [401,403,429,503]:
            message = dialog.realtime_error_message(InvalidStatus(Response(status,'Rejected',Headers(),b'secret-body')))
            self.assertIn(str(status),message)
            self.assertNotIn('secret-body',message)
