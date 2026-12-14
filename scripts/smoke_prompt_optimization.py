"""Validate compact prompts against configured text models without DB writes."""
from __future__ import annotations

import argparse
import asyncio
from copy import deepcopy
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app import main
from backend.app.services.dashscope_analyzer import analyze_report_file, summarize_voice_qa
from backend.app.services.dialogue_coach import DialogueCoach
from backend.app.services.assessment import render_main
from backend.app.services.prompt_templates import (TRUST_BOUNDARY, build_coaching_prompt,
    build_report_analysis_prompt, build_review_prompt, build_voice_prompt, build_voice_qa_summary_prompt)
from backend.app.services.prompt_context import coaching_evidence


async def run(session_id: str) -> None:
    source = main.store.get(session_id)
    analysis = deepcopy(source.result)
    before = deepcopy(analysis)
    config = main.config_store.require_private()
    output = ROOT / 'output/acceptance'
    output.mkdir(parents=True, exist_ok=True)
    common = dict(student_name='系统合成验收', course_name=source.course_name,
                  assignment_name=source.assignment_name, assignment_requirements=source.assignment_requirements)
    measuring = dict(common, student_name=source.student_name)
    first = analysis['question_plan'][0]
    metrics = dict(summary_without_qa=len(build_voice_qa_summary_prompt(**measuring,
        report_analysis=json.dumps(analysis, ensure_ascii=False), qa_records='[]')),
        coaching_system=len(TRUST_BOUNDARY+'\n'+build_coaching_prompt(question=first,
            evidence=coaching_evidence(first,analysis), interactions=0, must_advance=False)),
        analysis_prompt=len(TRUST_BOUNDARY+build_report_analysis_prompt(**measuring, assignment_spec=source.assignment_spec)),
        review_prompt=len(TRUST_BOUNDARY+build_review_prompt(source.assignment_spec,'all',source.assignment_requirements)),
        saved_voice_prompt=len(build_voice_prompt(analysis, source.course_name)))
    coach = DialogueCoach(config)
    cases = []
    try:
        for focus, answer in [('design','我这样设计是为了避免关键字被当成普通变量名，我会分别输入两类名字来核对。'),
                              ('gap','这里我还不太清楚，你能给一个简单的例子吗？'),
                              ('ai_reflection','我没有用AI，主要对照课件自己写。我试了正常输入，但有些边界情况还没验证。')]:
            if focus == 'ai_reflection':
                base=analysis['question_plan'][-1]
                question=dict(base,interview_focus=focus,question=base.get('reflection_follow_up') or base['question'],question_type='open',options=[],correct_option=None)
            else:
                question = next(q for q in analysis['question_plan'] if q.get('interview_focus') == focus)
            reply = await coach.respond(question=question, history=[dict(role='assistant',content=render_main(question)),
                dict(role='user',content=answer)], evidence=coaching_evidence(question,analysis), interactions=0, must_advance=False)
            assert reply.question
            cases.append(dict(focus=focus, answer=answer, reply=reply.model_dump()))
            print(json.dumps(cases[-1],ensure_ascii=False),flush=True)
    finally:
        await coach.close()
    assert sum(case['reply']['source'] == 'model' for case in cases) >= 2, 'Most coaching replies used fallback'

    # A genuine partial round must remain partial; no invented reflection score.
    rounds = [s for s in main.store.list_interviews(source.id) if main.store.list_qa_records(s.id)]
    assert rounds, 'A saved partial round is required'
    partial = rounds[0]
    records = [r.model_dump(mode='json') for r in main.store.list_qa_records(partial.id)]
    partial_grade = await asyncio.to_thread(summarize_voice_qa, **common, file_path=partial.stored_path,
        report_analysis=deepcopy(partial.result), qa_records=records, config=config)
    assert partial_grade['status'] == 'insufficient_qa'
    assert partial_grade['reflection']['assessment_status'] == 'not_assessed'
    print(json.dumps(dict(partial_status=partial_grade['status'],reflection=partial_grade['reflection']['assessment_status']),ensure_ascii=False),flush=True)

    # Exercise the complete current question directory and dimension citations with
    # explicitly synthetic answers, not scores written to an actual student row.
    full = deepcopy(analysis)
    full_records, events = [], []
    for index,q in enumerate(full['question_plan']):
        ctx = q.get('report_context',{})
        answer = (f"我的理解是：{ctx.get('report_summary',ctx.get('implementation_details',''))[:240]}。"
                  '我会用正常和边界输入比较预期与实际，没验证的部分会明确标注。')
        if q['category'] == 'ai_experience':
            answer = 'AI帮我比较思路，最终取舍由我作出。我亲自检查了关键字和普通名字的样例，修改了分类规则；未检查的建议不会直接当作正确。'
        rid = f'synthetic_{index:02}'
        full_records.append(dict(id=rid,question=q['question'],answer=answer))
        events.append(dict(record_id=rid,question_id=q['id'],category=q['category'],kind='main',assistance='none',answer=answer))
    if full['question_plan'][-1].get('reflection_follow_up'):
        last=full['question_plan'][-1]
        answer='AI帮我比较思路，最终取舍由我作出。我用自己的样例检查建议，并修改了不符合预期的部分。'
        full_records.append(dict(id='synthetic_reflection',question=last['reflection_follow_up'],answer=answer))
        events.append(dict(record_id='synthetic_reflection',question_id=last['id'],category='ai_experience',kind='dialogue',assistance='none',answer=answer))
    full['interview_evidence'] = events
    full_grade = await asyncio.to_thread(summarize_voice_qa, **common, file_path=source.stored_path,
        report_analysis=full,qa_records=full_records,config=config)
    assert full_grade['status'] == 'final' and not full_grade['missing_required_questions']
    assert len(full_grade['question_coverage']) == len(full['question_plan'])
    print(json.dumps(dict(full_synthetic_status=full_grade['status'],questions=len(full_records)),ensure_ascii=False),flush=True)

    # Check the new file-review -> synthesis -> separate planner prompts together.
    sample = await asyncio.to_thread(analyze_report_file, file_path=ROOT/'examples/compiler-lab1/lex.l',
        **common, assignment_spec=source.assignment_spec, stage_id='all', config=config)
    assert sample['_meta']['reviewed_files'] == 1 and len(sample['stage_assessments']) == 4
    assert sample['question_plan'] and all(q.get('correct_option') is None for q in sample['question_plan']
        if q.get('choice_evaluation') == 'reasoning')
    assert sample['_interview_plan_generation']['status'] in {'model','model_with_fallback'}
    assert analysis == before
    report = dict(passed=True,label='真实文本模型验收；合成回答/评分不写入数据库',metrics=metrics,
                  coaching=cases,partial_grade=partial_grade,full_synthetic_grade=full_grade,
                  sample_review_meta=sample['_meta'],sample_plan_generation=sample['_interview_plan_generation'])
    (output/'prompt-optimization-live.json').write_text(json.dumps(report,ensure_ascii=False,indent=2))
    (output/'prompt-optimization-after.json').write_text(json.dumps(metrics,ensure_ascii=False,indent=2))
    print(json.dumps(dict(passed=True,metrics=metrics,sample_plan_status=sample['_interview_plan_generation']['status']),ensure_ascii=False),flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live',action='store_true',required=True)
    parser.add_argument('--session-id',default='d176a11824de4c5e95b8cdf72e938fbc')
    asyncio.run(run(parser.parse_args().session_id))
