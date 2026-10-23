"""Opt-in live acceptance against an isolated API; uses synthesized speech, never the microphone."""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
from pathlib import Path
import subprocess
import wave

import httpx
from websockets.asyncio.client import connect


async def run(base: str, output: Path) -> None:
    output.mkdir(parents=True, exist_ok=True)
    async with httpx.AsyncClient(base_url=base, trust_env=False, timeout=180) as api:
        for _ in range(100):
            rows = (await api.get("/api/sessions")).json()
            sources = {row.get("student_number"): row for row in rows if row.get("student_number") in {"20260001", "20260002"}}
            if len(sources) == 2 and all(row["status"] == "completed" for row in sources.values()): break
            if any(row["status"] == "failed" for row in sources.values()): raise RuntimeError("Live batch analysis failed")
            await asyncio.sleep(2)
        else: raise RuntimeError("Timed out waiting for live analyses")
        a, b = sources["20260001"], sources["20260002"]
        before = (await api.get(f"/api/sessions/{a['id']}")).json()["result"]
        def digest(data): return hashlib.sha256(json.dumps(data, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        async def fork(source, save):
            response = await api.post(f"/api/sessions/{source['id']}/interviews", json={"save_markdown": save})
            response.raise_for_status()
            return response.json()["session"]
        first, other, later = await fork(a, True), await fork(b, False), await fork(a, False)
        assert len({first["id"], other["id"], later["id"]}) == 3
        answers = ["词法分析把源代码拆成关键字、标识符、数字和运算符，还没有执行计算。",
                   "比如 int a 等于十二，会识别出 int 是关键字，a 是名字，十二是整数。",
                   "我会更换输入，核对每个记号的类型和顺序，还会测试空格和注释的处理。"]
        clips = []
        for index, answer in enumerate(answers):
            target = output / f"batch-answer-{index}.wav"
            subprocess.run(["say", "-v", "Tingting", "--file-format=WAVE", "--data-format=LEI16@16000", "-o", str(target), answer], check=True)
            with wave.open(str(target), "rb") as audio: clips.append(audio.readframes(audio.getnframes()))
        events, audio_bytes, users, feeder = [], 0, 0, None
        socket_url = base.replace("http", "ws", 1) + f"/api/sessions/{first['id']}/voice-qa"
        async with connect(socket_url, proxy=None, max_size=None) as socket:
            async def feed(pcm):
                await asyncio.sleep(.35)
                for start in range(0, len(pcm), 640):
                    await socket.send(pcm[start:start+640]); await asyncio.sleep(.02)
                for _ in range(150):
                    await socket.send(b"\0" * 640); await asyncio.sleep(.02)
            try:
                async with asyncio.timeout(180):
                    async for packet in socket:
                        if isinstance(packet, bytes): audio_bytes += len(packet); continue
                        event = json.loads(packet)
                        events.append(event)
                        if event["type"] in {"model_text", "user_text"}: print(json.dumps(event, ensure_ascii=False), flush=True)
                        if event["type"] == "error": raise RuntimeError(event.get("message"))
                        if event["type"] == "user_text":
                            users += 1
                            if feeder: feeder.cancel()
                        if event["type"] == "audio_end":
                            if users >= len(clips): await socket.send(json.dumps({"type": "finish"}))
                            else: feeder = asyncio.create_task(feed(clips[users]))
                        if event["type"] == "done": break
            finally:
                if feeder:
                    feeder.cancel()
                    await asyncio.gather(feeder, return_exceptions=True)
        assert users == 3 and audio_bytes > 0
        graded = await api.post(f"/api/sessions/{first['id']}/voice-qa-summary")
        graded.raise_for_status()
        saved = (await api.get(f"/api/sessions/{first['id']}")).json()
        markdown = await api.get(f"/api/sessions/{first['id']}/markdown")
        markdown.raise_for_status()
        assert "验收学生甲" in markdown.text and "验收学生乙" not in markdown.text
        assert "完整语音文字记录" in markdown.text and "综合得分" in markdown.text
        for clean in [other, later]:
            result = (await api.get(f"/api/sessions/{clean['id']}")).json()["result"]
            assert not result.get("voice_transcript") and not result.get("final_assessment")
            assert (await api.get(f"/api/sessions/{clean['id']}/qa-records")).json() == []
            assert (await api.get(f"/api/sessions/{clean['id']}/markdown")).status_code == 404
        after = (await api.get(f"/api/sessions/{a['id']}")).json()["result"]
        assert digest(before) == digest(after)
        result = dict(passed=True, isolated_api=base, analysis_ids=[a["id"], b["id"]],
            interview_ids=[first["id"], other["id"], later["id"]], recognized_answers=users,
            transcript_messages=len(saved["result"].get("voice_transcript", [])), audio_seconds=audio_bytes / 4 / 24000,
            final_status=graded.json()["assessment"]["status"], final_score=graded.json()["assessment"]["final_score"],
            markdown_path=saved["session"]["markdown_path"], source_analysis_unchanged=True,
            other_student_and_round_clean=True, events=events)
        (output / "batch-live-acceptance.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
        print(json.dumps({key: value for key, value in result.items() if key != "events"}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--api-base", required=True)
    parser.add_argument("--output", type=Path, default=Path("output/acceptance"))
    args = parser.parse_args()
    asyncio.run(run(args.api_base.rstrip("/"), args.output))
