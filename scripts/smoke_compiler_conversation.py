"""Exercise real adaptive coaching and speech with synthetic student answers, without DB writes."""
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

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from backend.app import main
from backend.app.services.compiler_migration import migrate_analysis
from backend.app.services.prompt_templates import build_voice_prompt


async def run(session_id):
    out=ROOT/'output/acceptance';out.mkdir(parents=True,exist_ok=True)
    session=main.store.get(session_id)
    spec=json.loads((ROOT/'data/courses/compiler-2026.json').read_text())['assignment_spec']
    analysis=migrate_analysis(session.result,spec,course_name=session.course_name,previous_spec=session.assignment_spec,
        previous_stage=session.stage_id,previous_requirements=session.assignment_requirements)
    analysis=deepcopy(analysis);analysis['question_plan']=analysis['question_plan'][:1]
    analysis['voice_qa_prompt']=build_voice_prompt(analysis,session.course_name)
    # Use a detached namespace so lifecycle code cannot claim or alter a real row.
    session=SimpleNamespace(status='completed',result=analysis,student_user_id=None,source_analysis_id=None)
    answers=['我选第一项。','我明白了，是先把数字和加号识别出来，还没有计算结果。',
        '像abc这样的就是名字，十二这样的就是数字，再交给语法分析检查结构。',
        '我会换几个输入，核对记号的类型和顺序，再检查后面的运算规则。']
    clips=[]
    for index,answer in enumerate(answers):
        wav=out/f'conversation-answer-{index}.wav'
        subprocess.run(['say','-v','Tingting','--file-format=WAVE','--data-format=LEI16@16000','-o',str(wav),answer],check=True)
        with wave.open(str(wav),'rb') as stream:clips.append(stream.readframes(stream.getnframes()))
    inbox=asyncio.Queue();events=[];records=[];updates=[];feeders=[];audio_bytes=0;answer_index=0
    async def feed(pcm):
        await asyncio.sleep(.4)
        for start in range(0,len(pcm),640):
            await inbox.put({'bytes':pcm[start:start+640]});await asyncio.sleep(.02)
        for _ in range(150):
            await inbox.put({'bytes':b'\0'*640});await asyncio.sleep(.02)
    async def send_json(event):
        nonlocal answer_index
        events.append(event)
        if event['type']=='error':raise RuntimeError(event.get('message'))
        if event['type'] in {'model_text','user_text'}:print(json.dumps(event,ensure_ascii=False),flush=True)
        if event['type']=='audio_end':
            # Text is emitted before TTS; wait until the audio finishes to avoid barge-in.
            last_text=next((e for e in reversed(events) if e['type']=='model_text'),{})
            if last_text.get('ended'):return
            for task in feeders:task.cancel()
            if answer_index>=len(clips):raise RuntimeError('Exceeded the three allowed interaction rounds')
            feeders.append(asyncio.create_task(feed(clips[answer_index])));answer_index+=1
    async def send_bytes(payload):
        nonlocal audio_bytes
        audio_bytes+=len(payload)
    async def no_op():pass
    def save(**kwargs):
        record=SimpleNamespace(id=f'synthetic_{len(records)}',**kwargs);records.append(record);return record
    ws=SimpleNamespace(accept=no_op,receive=inbox.get,send_json=send_json,send_bytes=send_bytes,close=no_op)
    try:
        with patch.object(main.store,'get',return_value=session),patch.object(main.store,'add_qa_record',side_effect=save),\
             patch.object(main.store,'update_result',side_effect=lambda sid,value:updates.append(value)):
            await asyncio.wait_for(main.voice_qa_websocket(ws,session_id),180)
    finally:
        for task in feeders:task.cancel()
        await asyncio.gather(*feeders,return_exceptions=True)
    result=updates[-1];round_info=result['voice_interview']
    assert round_info['main_questions_asked']==1
    assert 2<=round_info['follow_up_questions_asked']<=3
    assert len(records)==1+round_info['follow_up_questions_asked']
    assert all(event['source']=='model' for event in round_info['teaching_feedback'])
    assert any(event['type']=='thinking' for event in events) and audio_bytes>0
    assert all(event['kind'] in {'main','dialogue'} for event in result['interview_evidence'])
    report=dict(label='系统合成语音验收，未修改学生记录或成绩',passed=True,main_questions=1,
        interactions=round_info['follow_up_questions_asked'],audio_seconds=audio_bytes/4/24000,
        events=events,feedback=round_info['teaching_feedback'],answer_evidence=result['interview_evidence'])
    (out/'compiler-conversational-voice.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    print(json.dumps({k:v for k,v in report.items() if k not in {'events','feedback','answer_evidence'}},ensure_ascii=False),flush=True)


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true',required=True)
    parser.add_argument('--session-id',default='5ecb635a83084bfd990c78b163b7bf95')
    asyncio.run(run(parser.parse_args().session_id))
