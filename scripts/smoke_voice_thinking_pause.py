"""Verify a real ASR thinking pause with synthetic speech, no microphone or DB writes."""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
import time
import wave

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app.services.config_store import config_store
from backend.app.services.realtime_dialog import (ASR_END_WINDOW_MS, CONTROLLED_VOICE_PROMPT,
    RealtimeDialogClient, RealtimeConfigError, collect_texts, provider_error_message)


async def run():
    output = ROOT / 'output/acceptance'
    output.mkdir(parents=True, exist_ok=True)
    audio = []
    for index, text in enumerate(['我先把输入中的词分成记号。', '然后把记号交给语法分析，再核对语法树。']):
        path = output / f'thinking-pause-{index}.wav'
        subprocess.run(['say', '-v', 'Tingting', '--file-format=WAVE', '--data-format=LEI16@16000',
                        '-o', str(path), text], check=True)
        with wave.open(str(path), 'rb') as source:
            audio.append(source.readframes(source.getnframes()))
    client = RealtimeDialogClient(system_prompt=CONTROLLED_VOICE_PROMPT, config=config_store.read_private())
    result = dict(passed=False, synthetic=True, student_records_written=0,
                  end_window_ms=ASR_END_WINDOW_MS, pause_seconds=3, recognized='', final_at=None)
    try:
        await client.connect()
        await client.say_hello('请说说自己的处理思路，可以慢慢想。')
        while True:
            event = await asyncio.wait_for(client.receive(), 30)
            if event.get('message_type') == 'SERVER_ERROR':
                raise RealtimeConfigError(provider_error_message(event))
            if event.get('event') == 359:
                break
        started = time.monotonic()

        async def stream(pcm):
            for offset in range(0, len(pcm), 640):
                await client.send_audio(pcm[offset:offset+640])
                await asyncio.sleep(.02)

        async def feed():
            await stream(audio[0])
            result['first_part_finished_at'] = round(time.monotonic()-started, 2)
            await stream(b'\0' * (16000*2*3))
            await stream(audio[1])
            result['second_part_finished_at'] = round(time.monotonic()-started, 2)
            await stream(b'\0' * (16000*2*(ASR_END_WINDOW_MS//1000+2)))

        async def receive():
            while True:
                event = await client.receive()
                if event.get('message_type') == 'SERVER_ERROR':
                    raise RealtimeConfigError(provider_error_message(event))
                if event.get('event') in {451, 452, 453, 459}:
                    texts = collect_texts(event.get('payload_msg'))
                    if texts:
                        result['recognized'] = texts[-1]
                    if event.get('event') == 459:
                        result['final_at'] = round(time.monotonic()-started, 2)
                        return

        await asyncio.wait_for(asyncio.gather(feed(), receive()), 60)
        result['passed'] = (result['final_at'] >= result['second_part_finished_at'] + ASR_END_WINDOW_MS/1000 - 1.5
                            and '记号' in result['recognized'] and '语法' in result['recognized'])
    finally:
        await client.close()
        (output / 'voice-thinking-pause-live.json').write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(result, ensure_ascii=False), flush=True)
    assert result['passed'], result


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True)
    parser.parse_args()
    asyncio.run(run())
