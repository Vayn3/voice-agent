"""Read-only live acceptance of logical mains, recall choices and guided scoring."""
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
from backend.app.services.compiler_migration import migrate_analysis
from backend.app.services.dashscope_analyzer import summarize_voice_qa
from backend.app.services.prompt_templates import build_voice_prompt

OUT = ROOT / "output/acceptance"


def sample(session_id):
    session = main.store.get(session_id)
    spec = json.loads((ROOT / "data/courses/compiler-2026.json").read_text())["assignment_spec"]
    session.result = migrate_analysis(session.result, spec, course_name=session.course_name,
        previous_spec=session.assignment_spec, previous_stage=session.stage_id, previous_requirements=session.assignment_requirements)
    return session


async def voice(session):
    analysis = deepcopy(session.result)
    analysis["question_plan"] = [analysis["question_plan"][-1]]  # One main with three distinct hints.
    analysis["voice_qa_prompt"] = build_voice_prompt(analysis, session.course_name)
    session = session.model_copy(update={"result": analysis})
    wav = OUT / "guided-unknown.wav"
    subprocess.run(["say", "-v", "Tingting", "--file-format=WAVE", "--data-format=LEI16@16000",
                    "-o", str(wav), "这个我不太了解。"], check=True)
    with wave.open(str(wav), "rb") as audio:
        pcm = audio.readframes(audio.getnframes())
    inbox = asyncio.Queue(); events = []; feeders = []; records = []; updates = []; audio_bytes = 0
    async def feed():
        await asyncio.sleep(.4)
        for start in range(0, len(pcm), 640):
            await inbox.put({"bytes": pcm[start:start+640]}); await asyncio.sleep(.02)
        for _ in range(150):
            await inbox.put({"bytes": b"\0" * 640}); await asyncio.sleep(.02)
    async def send_json(event):
        events.append(event)
        if event["type"] == "error": raise RuntimeError(event.get("message"))
        if event["type"] == "model_text" and not event.get("ended"):
            print(event["text"], flush=True)
            for task in feeders: task.cancel()
            feeders.append(asyncio.create_task(feed()))
    async def send_bytes(data):
        nonlocal audio_bytes
        audio_bytes += len(data)
    async def no_op(): pass
    def save(**kwargs):
        record = SimpleNamespace(id=f"synthetic_{len(records)}", **kwargs)
        records.append(record)
        return record
    ws = SimpleNamespace(accept=no_op, receive=inbox.get, send_json=send_json, send_bytes=send_bytes, close=no_op)
    try:
        with patch.object(main.store, "get", return_value=session), patch.object(main.store, "add_qa_record", side_effect=save), \
             patch.object(main.store, "update_result", side_effect=lambda sid, result: updates.append(result)):
            await asyncio.wait_for(main.voice_qa_websocket(ws, session.id), 150)
    finally:
        for task in feeders: task.cancel()
        await asyncio.gather(*feeders, return_exceptions=True)
    evidence = updates[-1]
    assert evidence["voice_interview"]["main_questions_asked"] == 1
    assert evidence["voice_interview"]["follow_up_questions_asked"] == 3
    assert len(records) == 4 and audio_bytes > 0
    assert [event["guidance_level"] for event in evidence["interview_evidence"]] == [0,1,2,3]
    result = dict(label="系统合成语音测试，未写入学生记录", passed=True, main_questions=1, hints=3,
                  audio_seconds=audio_bytes / 4 / 24000, events=events)
    (OUT / "compiler-guided-voice.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print("Voice passed: one main, three choice hints, then finish", flush=True)


def summary(session):
    analysis = deepcopy(session.result); records = []; evidence = []
    for question in analysis["question_plan"]:
        record = dict(id=f"main_{len(records)}", question=question["question"], answer="我不知道")
        records.append(record)
        evidence.append(dict(record_id=record["id"], question_id=question["id"], category=question["category"],
                             kind="main", guidance_level=0, answer=record["answer"]))
        for index, cue in enumerate(question["guidance_choices"][:2]):
            record = dict(id=f"hint_{len(records)}", question=question["follow_up_when_insufficient"][index], answer=cue["correct_option"])
            records.append(record)
            evidence.append(dict(record_id=record["id"], question_id=question["id"], category=question["category"],
                kind="hint", guidance_level=index+1, choice_correct=True, selected_option=cue["correct_option"], answer=record["answer"]))
    analysis["interview_evidence"] = evidence
    print(f"Checking guided scoring for {len(analysis['question_plan'])} main questions and {len(records)} synthetic answers", flush=True)
    assessment = summarize_voice_qa(file_path=session.stored_path, student_name="系统合成验收（非学生成绩）",
        course_name=session.course_name, assignment_name=session.assignment_name,
        assignment_requirements=json.loads((ROOT / "data/courses/compiler-2026.json").read_text())["assignment_requirements"],
        report_analysis=analysis, qa_records=records, config=main.config_store.require_private())
    assert assessment["status"] == "final", assessment["missing_required_questions"]
    assert all(assessment[name]["score"] <= 65 for name in ["theory", "code_familiarity", "reflection"])
    result = dict(label="系统合成回答验收，未写入学生成绩", passed=True, main_questions=len(analysis["question_plan"]),
                  synthetic_answers=len(records), assessment=assessment)
    (OUT / "compiler-guided-summary.json").write_text(json.dumps(result, ensure_ascii=False, indent=2))
    print(json.dumps(dict(passed=True, status=assessment["status"], final_score=assessment["final_score"],
        theory=assessment["theory"]["score"], familiarity=assessment["code_familiarity"]["score"])), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true", required=True)
    parser.add_argument("--mode", choices=["voice", "summary"], required=True)
    parser.add_argument("--session-id", default="5ecb635a83084bfd990c78b163b7bf95")
    args = parser.parse_args(); OUT.mkdir(parents=True, exist_ok=True)
    session = sample(args.session_id)
    if args.mode == "voice": asyncio.run(voice(session))
    else: summary(session)
