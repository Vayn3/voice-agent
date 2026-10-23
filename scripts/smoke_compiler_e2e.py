"""Real service acceptance with a PDF, source ZIP and explicitly synthetic voice answers."""
from __future__ import annotations

import argparse
import asyncio
from array import array
import json
import subprocess
import sys
import time
import wave
from pathlib import Path

import httpx
import websockets
from openai import OpenAI

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app.services.config_store import config_store

OUT = ROOT / "output/acceptance"
OUT.mkdir(parents=True, exist_ok=True)
FACTS = """这是编译技术实验一的合成语音验收样例，非真实学生答辩。
lex.l关键字规则早于ID；最长匹配优先，等长取规则顺序，if为KW而ifx为ID。
手工manual.c有START/IDENTIFIER/INTEGER状态，循环读单词，边界字符用ungetc回退；
读完整ID后查关键字表；运算符前瞻一字符；@报ERROR后继续扫描；EOF终止。
token最多255字节，过长消费完整token再报token-too-long。Flex没有相同长度限制。
五组测试各跑两个扫描器，另一个手工溢出恢复测试全部通过，证据run-results.json。
不支持小数、字符串、注释、多字节ID。float/char只是关键字。没有AST/符号表/IR/目标代码。
学到最长匹配和优先级区别、正则到自动机的对应；后续学习AST。
用AI辅助规则测试和报告，实际编译与输出断言验证；AI内容要人工审查。
课程感受：可视化token有助理解理论，回退与EOF处理容易出错。
建议增加关键字边界、错误恢复、长单词及token到AST的连续案例。
"""


def make_answer(question: str, config) -> str:
    client = OpenAI(api_key=config.dashscope_api_key, base_url=config.dashscope_base_url,
                    timeout=90, max_retries=1)
    response = client.chat.completions.create(
        model=config.dashscope_code_model,
        messages=[{"role": "system", "content": "你是系统验收中的模拟学生，回答用于合成语音，不是真实成绩。只据给定事实回答当前问题。用自然中文1至3句话，最多100个汉字，不用Markdown。不声称完成未完成工作。"},
                  {"role": "user", "content": FACTS + "\n当前问题：" + question}],
        max_tokens=350,
        **({"extra_body": {"enable_thinking": False}}
           if config.dashscope_code_model.startswith(("qwen3.5", "qwen3.6", "qwen3.7", "qwen3.8")) else {}),
    )
    return response.choices[0].message.content.strip()


def synthesize(text: str, index: int) -> bytes:
    target = OUT / f"synthetic-answer-{index:02}.wav"
    subprocess.run(["say", "-v", "Tingting", "--file-format=WAVE", "--data-format=LEI16@16000",
                    "-o", str(target), text], check=True, capture_output=True)
    with wave.open(str(target), "rb") as audio:
        assert audio.getnchannels() == 1 and audio.getsampwidth() == 2 and audio.getframerate() == 16000
        return audio.readframes(audio.getnframes())


async def voice_acceptance(base: str, sid: str, config, evidence: dict):
    ws_url = base.replace("http://", "ws://").replace("https://", "wss://") + f"/api/sessions/{sid}/voice-qa"
    pcm_out = bytearray()
    raw_audio = OUT / "received-assistant-voice.f32"
    raw_audio.write_bytes(b"")
    sending = None
    answer_count = 0

    async def send_answer(ws, question, index):
        answer = await asyncio.to_thread(make_answer, question, config)
        pcm = await asyncio.to_thread(synthesize, answer, index)
        evidence["synthetic_answers"].append(dict(question=question, answer=answer,
                                                   audio_bytes=len(pcm), sample_rate=16000))
        print(f"Sending synthetic answer {index}: {len(pcm)} PCM bytes", flush=True)
        await asyncio.sleep(.6)
        for start in range(0, len(pcm), 640):
            await ws.send(pcm[start:start + 640])
            await asyncio.sleep(.02)
        # ASR VAD needs trailing silence to finalize a turn.
        for _ in range(120):
            await ws.send(b"\0" * 640)
            await asyncio.sleep(.02)

    async with websockets.connect(ws_url, max_size=8 * 1024 * 1024, ping_interval=None, proxy=None) as ws:
        deadline = time.monotonic() + 600
        while time.monotonic() < deadline:
            msg = await asyncio.wait_for(ws.recv(), timeout=90)
            if isinstance(msg, bytes):
                pcm_out.extend(msg)
                with raw_audio.open("ab") as stream:
                    stream.write(msg)
                continue
            event = json.loads(msg)
            evidence["voice_events"].append(event)
            print(f"Voice event {event.get('type')}: {event.get('text', event.get('message', ''))[:140]}", flush=True)
            if event["type"] == "error":
                raise RuntimeError(event.get("message", "Voice error"))
            if event["type"] == "ready":
                assert event["sample_rate"] == 24000 and event["sample_format"] == "float32"
            elif event["type"] == "model_text" and not event.get("ended"):
                if sending:
                    await sending
                answer_count += 1
                if answer_count > 96:
                    await ws.send(json.dumps({"type": "finish"}))
                    raise RuntimeError("Voice exceeded 24 main questions plus at most three hints each")
                sending = asyncio.create_task(send_answer(ws, event["text"], answer_count))
            elif event["type"] == "done":
                if sending:
                    if not sending.done():
                        sending.cancel()
                    await asyncio.gather(sending, return_exceptions=True)
                evidence["voice_done"] = True
                break
        else:
            raise TimeoutError("Voice acceptance timed out")
    floats = array("f")
    floats.frombytes(pcm_out)
    if sys.byteorder != "little":
        floats.byteswap()
    ints = array("h", [int(max(-1., min(1., f)) * 32767) for f in floats])
    if sys.byteorder != "little":
        ints.byteswap()
    with wave.open(str(OUT / "received-assistant-voice.wav"), "wb") as audio:
        audio.setnchannels(1)
        audio.setsampwidth(2)
        audio.setframerate(24000)
        audio.writeframes(ints.tobytes())
    evidence["received_voice_bytes"] = len(pcm_out)
    assert len(pcm_out) > 0, "No actual TTS audio received"
    assert any(e["type"] == "user_text" for e in evidence["voice_events"]), "No ASR answer received"


def run(base: str, resume: str | None, voice: bool, summarize_existing: bool = False):
    config = config_store.require_private()
    evidence = dict(label="真实API与真实语音协议验收；回答为合成语音，非学生成绩", passed=False,
                    synthetic_answers=[], voice_events=[], voice_done=False)
    evidence_path = OUT / "compiler-e2e.json"
    if summarize_existing:
        previous = json.loads(evidence_path.read_text(encoding="utf-8"))
        assert resume and previous.get("session_id") == resume
        assert previous.get("voice_done") and previous.get("received_voice_bytes", 0) > 0
        evidence = previous
        evidence["passed"] = False
        evidence.pop("error", None)
    try:
        # The local API should not pass through the macOS system HTTP proxy.
        with httpx.Client(base_url=base, timeout=180, trust_env=False) as api:
            health = api.get("/api/health")
            health.raise_for_status()
            teacher = api.post("/api/auth/login", json={"username": "teacher", "password": "teacher123"}).json()
            student_response = api.post("/api/auth/login", json={"username": "student", "password": "student123"})
            student_response.raise_for_status()
            student = student_response.json()
            courses = api.get("/api/courses", params={"teacher_user_id": teacher["id"]}).json()
            assert any(c["id"] == "COMP2026" and len(c["assignment_spec"]["stages"]) == 4 for c in courses)
            enrolled = api.post("/api/courses/COMP2026/enroll", json={"student_user_id": student["id"], "student_name": student["display_name"]})
            enrolled.raise_for_status()
            if resume:
                sid = resume
            else:
                pdf = ROOT / "output/pdf/compiler-lab1-sample-report.pdf"
                archive = ROOT / "output/pdf/compiler-lab1-submission.zip"
                with pdf.open("rb") as report, archive.open("rb") as source:
                    response = api.post("/api/courses/COMP2026/sessions",
                        data={"student_name": "系统验收样例（合成语音非学生）", "student_user_id": student["id"], "stage_id": "all"},
                        files=[("submission_files", (pdf.name, report, "application/pdf")),
                               ("submission_files", (archive.name, source, "application/zip"))])
                response.raise_for_status()
                sid = response.json()["session"]["id"]
            evidence["session_id"] = sid
            print("Session: " + sid, flush=True)
            deadline = time.monotonic() + 900
            previous = None
            while time.monotonic() < deadline:
                response = api.get(f"/api/sessions/{sid}")
                response.raise_for_status()
                analyzed = response.json()
                status = analyzed["session"]["status"]
                if status != previous:
                    print("Analysis: " + status, flush=True)
                    previous = status
                if status == "failed":
                    raise RuntimeError(analyzed["session"]["error"])
                if status == "completed":
                    evidence["analysis"] = analyzed
                    break
                time.sleep(3)
            else:
                raise TimeoutError("Report analysis timed out")
            result = analyzed["result"]
            assert result["_meta"]["reviewed_files"] == 6
            assert {s["stage_id"] for s in result["stage_assessments"]} == {"phase1", "phase2", "phase3", "phase4"}
            assert {q["category"] for q in result["question_plan"]} >= {"implementation", "theory", "ai_experience"}
            assert len(result["question_plan"]) <= 5
            print(f"Reviewed {result['_meta']['reviewed_files']} files; {len(result['question_plan'])} questions", flush=True)
            evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2))
            if voice:
                asyncio.run(voice_acceptance(base, sid, config, evidence))
            if voice or summarize_existing:
                records = api.get(f"/api/sessions/{sid}/qa-records")
                records.raise_for_status()
                evidence["qa_records"] = records.json()
                assert evidence["qa_records"], "Voice transcript not persisted"
                summary = api.post(f"/api/sessions/{sid}/voice-qa-summary")
                summary.raise_for_status()
                evidence["summary"] = summary.json()
                assert evidence["summary"]["assessment"]["status"] == "final", evidence["summary"]["assessment"].get("missing_required_questions")
                print("Summary and required coverage: PASS", flush=True)
            evidence["passed"] = True
    except Exception as exc:
        evidence["error"] = str(exc)
        raise
    finally:
        evidence_path.write_text(json.dumps(evidence, ensure_ascii=False, indent=2), encoding="utf-8")
        print("Evidence: " + str(evidence_path), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True, help="Call the configured billable APIs")
    parser.add_argument("--voice", action="store_true", help="Send synthetic Mandarin PCM through the real voice service")
    parser.add_argument("--resume-session", help="Reuse an already analyzed sample session")
    parser.add_argument("--summarize-existing", action="store_true", help="Retry only summary using preserved real voice evidence")
    parser.add_argument("--base-url", default="http://127.0.0.1:8000")
    args = parser.parse_args()
    run(args.base_url, args.resume_session, args.voice, args.summarize_existing)
