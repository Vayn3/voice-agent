"""Prepare plain question plans and verify live coaching without changing student records."""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
import hashlib
import json
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from backend.app.store import store
from backend.app.services.compiler_migration import migrate_analysis
from backend.app.services.config_store import config_store
from backend.app.services.dialogue_coach import DialogueCoach
from backend.app.services.method_questions import CODE_DETAIL, TECHNICAL_QUESTION
from backend.app.services.prompt_context import coaching_evidence
from backend.app.services.report_interview import PLAN_VERSION, refine_report_plan


def source_fingerprint(result):
    fields = ['stage_assessments', 'stage_progress', 'report_brief', 'file_reviews', 'question_plan']
    return hashlib.sha256(json.dumps({key: result.get(key) for key in fields},
        ensure_ascii=False, sort_keys=True).encode()).hexdigest()


def prepare(session, catalog, config):
    baseline = migrate_analysis(session.result, catalog['assignment_spec'], course_name=session.course_name,
        previous_spec=session.assignment_spec, previous_stage=session.stage_id, previous_requirements=session.assignment_requirements)
    metadata = deepcopy(baseline['_interview_plan_generation'])
    baseline['_interview_plan_generation']['status'] = 'pending'
    prepared = refine_report_plan(baseline, config)
    generation = {**metadata, **prepared['_interview_plan_generation']}
    for question in prepared['question_plan']:
        wording = question['question'] + ''.join(question.get('options', []))
        assert len(question['question']) <= 100 and question['question'].count('？') <= 1
        assert not CODE_DETAIL.search(wording) and not TECHNICAL_QUESTION.search(wording)
    return dict(id=session.id, source_fingerprint=source_fingerprint(session.result),
                question_plan=prepared['question_plan'], generation=generation)


async def check_coaching(prepared, config):
    coach = DialogueCoach(config)
    question = prepared['question_plan'][0]
    cases = []
    try:
        for answer in ['我还不太明白，你能用一个简单的例子说说吗？',
                       '我先把每个词认出来，再交给后面看它们能不能组成一句话。']:
            reply = await coach.respond(question=question, history=[dict(role='assistant',content=question['question']),
                dict(role='user',content=answer)], evidence=coaching_evidence(question, {}), interactions=0, must_advance=False)
            assert not CODE_DETAIL.search(reply.feedback+reply.question)
            assert not TECHNICAL_QUESTION.search(reply.question)
            cases.append(dict(answer=answer, reply=reply.model_dump()))
    finally:
        await coach.close()
    return cases


def run():
    config = config_store.read_private()
    catalog = json.loads((ROOT/'data/courses/compiler-2026.json').read_text())
    sessions = [s for s in store.list() if s.course_id=='COMP2026' and s.status.value=='completed' and s.result]
    results = []
    with ThreadPoolExecutor(max_workers=3) as pool:
        futures = [pool.submit(prepare, s, catalog, config) for s in sessions]
        for future in as_completed(futures):
            item = future.result(); results.append(item)
            print(item['id'][:8], len(item['question_plan']), item['generation']['status'], flush=True)
    output = ROOT/'output/acceptance'
    output.mkdir(parents=True, exist_ok=True)
    path = output/f'policy{PLAN_VERSION}-prepared-plans.json'
    path.write_text(json.dumps(results, ensure_ascii=False, indent=2)); path.chmod(0o600)
    default = next((r for r in results if r['id']=='d75d378eafa34f4db5817a8c0ccaf6af'), results[0])
    coaching = asyncio.run(check_coaching(default, config))
    report = dict(passed=True, student_records_written=0, prepared_analyses=len(results), coaching=coaching)
    (output/'method-learning-live.json').write_text(json.dumps(report, ensure_ascii=False, indent=2))
    print(json.dumps(report, ensure_ascii=False), flush=True)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--live', action='store_true', required=True)
    parser.parse_args()
    run()
