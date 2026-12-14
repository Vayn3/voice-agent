"""Run one real ASR/coaching/TTS exchange with an intact saved plan and no DB writes."""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app import main
from backend.app.services.realtime_dialog import RealtimeDialogClient, ASR_END_WINDOW_MS


async def run(session_id: str) -> None:
    source = main.store.get(session_id)
    if source is None or not source.result:
        raise ValueError('Saved completed analysis required')
    analysis = deepcopy(source.result)
    plan_before = deepcopy(analysis['question_plan'])
    session = SimpleNamespace(status='completed', result=analysis, student_user_id=None, source_analysis_id=None)
    output = ROOT / 'output/acceptance'
    output.mkdir(parents=True, exist_ok=True)
    wav = output / 'prompt-budget-answer.wav'
    subprocess.run(['say', '-v', 'Tingting', '--file-format=WAVE', '--data-format=LEI16@16000',
                    '-o', str(wav), '我选第一项，避免把关键字当成变量名。我会分别输入关键字和普通名字，核对输出的记号类型。'], check=True)
    with wave.open(str(wav), 'rb') as audio:
        pcm = audio.readframes(audio.getnframes())
    inbox = asyncio.Queue()
    events, records, updates, feeders, clients = [], [], [], [], []
    audio_bytes = 0
    playback_count = 0

    async def feed():
        await asyncio.sleep(.4)
        for start in range(0, len(pcm), 640):
            await inbox.put({'bytes': pcm[start:start+640]})
            await asyncio.sleep(.02)
        for _ in range((ASR_END_WINDOW_MS + 1500) // 20):
            await inbox.put({'bytes': b'\0' * 640})
            await asyncio.sleep(.02)

    async def send_json(event):
        nonlocal playback_count
        events.append(event)
        if event['type'] in {'model_text', 'user_text', 'error'}:
            print(json.dumps(event, ensure_ascii=False), flush=True)
        if event['type'] == 'audio_end':
            playback_count += 1
            if playback_count == 1:
                feeders.append(asyncio.create_task(feed()))
            else:
                await inbox.put({'text': json.dumps({'type': 'finish'})})

    async def send_bytes(payload):
        nonlocal audio_bytes
        audio_bytes += len(payload)

    async def no_op(): pass

    def save(**kwargs):
        record = SimpleNamespace(id=f'synthetic_{len(records)}', **kwargs)
        records.append(record)
        return record

    def make_client(**kwargs):
        client = RealtimeDialogClient(**kwargs)
        clients.append(client)
        return client

    ws = SimpleNamespace(accept=no_op, receive=inbox.get, send_json=send_json, send_bytes=send_bytes, close=no_op)
    try:
        with patch.object(main.store, 'get', return_value=session), \
             patch.object(main.store, 'add_qa_record', side_effect=save), \
             patch.object(main.store, 'update_result', side_effect=lambda sid, value: updates.append(value)), \
             patch.object(main, 'RealtimeDialogClient', side_effect=make_client):
            await asyncio.wait_for(main.voice_qa_websocket(ws, session_id), timeout=150)
    finally:
        for task in feeders: task.cancel()
        await asyncio.gather(*feeders, return_exceptions=True)

    errors = [e['message'] for e in events if e['type'] == 'error']
    report = dict(label='完整题单合成语音验收，未修改学生记录或成绩',
                  passed=not errors and playback_count >= 2 and len(records) == 1,
                  plan_questions=len(plan_before), plan_unchanged=analysis['question_plan'] == plan_before,
                  system_role_bytes=len(clients[0].system_prompt.encode('utf-8')),
                  playback_count=playback_count, audio_seconds=round(audio_bytes/4/24000, 2),
                  qa_records=len(records), errors=errors, events=events,
                  feedback=(updates[-1].get('voice_interview', {}).get('teaching_feedback') if updates else []))
    (output / 'voice-prompt-budget-live.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps({k:v for k,v in report.items() if k not in {'events','feedback'}}, ensure_ascii=False), flush=True)
    assert report['passed'] and report['plan_unchanged'] and report['system_role_bytes'] < 1000, report['errors']
    assert any(event['type'] == 'user_text' for event in events)
    assert any(event['type'] == 'thinking' for event in events)
    assert report['feedback'], 'No coaching feedback generated'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True)
    parser.add_argument('--session-id', default='d176a11824de4c5e95b8cdf72e938fbc')
    asyncio.run(run(parser.parse_args().session_id))
