"""Exercise the real voice provider with synthetic 'I don't know' answers.

Database writes are replaced with an in-memory sink; no student grade changes.
"""
import argparse
import asyncio
import json
from pathlib import Path
import subprocess
import sys
from types import SimpleNamespace
from unittest.mock import patch
import wave

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from backend.app import main
from backend.app.store import store
from backend.app.services.compiler_migration import migrate_analysis


async def run(session_id):
    out=ROOT/'output/acceptance';out.mkdir(parents=True,exist_ok=True)
    wav=out/'unknown-synthetic-answer.wav'
    subprocess.run(['say','-v','Tingting','--file-format=WAVE','--data-format=LEI16@16000','-o',str(wav),'这个我不太了解。'],check=True)
    with wave.open(str(wav),'rb') as audio:pcm=audio.readframes(audio.getnframes())
    session=store.get(session_id)
    if not session or (session.result or {}).get('grading_policy',{}).get('version')!=2:
        raise RuntimeError('A four-stage analyzed session is required')
    catalog=json.loads((ROOT/'data/courses/compiler-2026.json').read_text())
    session.result=migrate_analysis(session.result,catalog['assignment_spec'],course_name=session.course_name,
        previous_spec=session.assignment_spec,previous_stage=session.stage_id,previous_requirements=session.assignment_requirements)
    inbox=asyncio.Queue();events=[];records=[];feeders=[];audio_bytes=0
    async def feed():
        await asyncio.sleep(.4)
        for start in range(0,len(pcm),640):
            await inbox.put({'bytes':pcm[start:start+640]});await asyncio.sleep(.02)
        for _ in range(120):
            await inbox.put({'bytes':b'\0'*640});await asyncio.sleep(.02)
    async def send_json(payload):
        events.append(payload)
        if payload['type'] in {'model_text','user_text','done','error'}:
            print(json.dumps(payload,ensure_ascii=False),flush=True)
        if payload['type']=='error':raise RuntimeError(payload.get('message'))
        if payload['type']=='model_text' and not payload.get('ended'):
            for task in feeders:task.cancel()
            feeders.append(asyncio.create_task(feed()))
    async def send_bytes(payload):
        nonlocal audio_bytes
        audio_bytes+=len(payload)
    async def no_op():pass
    def save(**kwargs):
        record=dict(id=f"voice_record_{len(records)}",question=kwargs['question'],answer=kwargs['answer'])
        records.append(record)
        return SimpleNamespace(**record)
    ws=SimpleNamespace(accept=no_op,receive=inbox.get,send_json=send_json,send_bytes=send_bytes,close=no_op)
    try:
        with patch.object(main.store,'get',return_value=session),patch.object(main.store,'add_qa_record',side_effect=save),patch.object(main.store,'update_result'):
            await asyncio.wait_for(main.voice_qa_websocket(ws,session_id),900)
    finally:
        for task in feeders:task.cancel()
        await asyncio.gather(*feeders,return_exceptions=True)
    questions=[e['text'] for e in events if e['type']=='model_text' and not e.get('ended')]
    expected=len(session.result['question_plan'])+sum(len(q.get('guidance_choices',[])) for q in session.result['question_plan'])
    assert len(questions)<=96
    assert len(questions)==expected, (len(questions),expected)
    assert len(records)==len(questions)
    progress=[e for e in events if e['type']=='interview_progress']
    assert max(e['main_questions_asked'] for e in progress)==len(session.result['question_plan'])
    evidence=dict(label='系统合成语音验收，未写入学生记录',passed=True,question_count=len(questions),
                  main_questions=len(session.result['question_plan']),audio_seconds=audio_bytes/4/24000,events=events,qa_records=records)
    (out/'compiler-four-stage-voice.json').write_text(json.dumps(evidence,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in evidence.items() if k not in {'events','qa_records'}},ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true',required=True)
    parser.add_argument('--session-id',default='6848fd83845a4e649a8dc9190893ef32')
    asyncio.run(run(parser.parse_args().session_id))
