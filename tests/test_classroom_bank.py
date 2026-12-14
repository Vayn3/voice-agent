"""Classroom questions precede, but never inflate, the student's stage defense."""
from copy import deepcopy
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend.app.services.assessment import Question, component_record_ids, validate_analysis
from backend.app.services.classroom_bank import draw_question, load_bank, with_classroom_question
from backend.app.services.compiler_migration import migrate_analysis
from backend.app.services.conversational_interview import ConversationalInterview
from backend.app.services.dialogue_coach import CoachingReply, DialogueCoach
from backend.app.services.evaluation_archive import analysis_snapshot
from backend.app.services.prompt_context import coaching_evidence, recorded_coverage, summary_context
from backend.app.services.prompt_templates import build_coaching_prompt
from test_compiler_progress import SPEC, submission


class ClassroomBankTests(unittest.IsolatedAsyncioTestCase):
    def test_random_cycles_do_not_repeat_until_the_bank_is_used_and_cross_cycle_is_not_adjacent(self):
        history = []
        for _ in range(36):
            question = draw_question(previous_question_ids=history)
            if history:
                self.assertNotEqual(question['id'], history[-1])
            history.append(question['id'])
        for start in (0, 12, 24):
            self.assertEqual(len(set(history[start:start+12])), 12)

    def test_historical_duplicate_draws_do_not_force_another_repeat(self):
        history = ['ppt_ch07_01', 'ppt_ch07_01', 'ppt_ch08_02']
        seen_candidates = []
        def choose(candidates):
            seen_candidates.extend(q['id'] for _,q in candidates)
            return candidates[0]
        with patch('backend.app.services.classroom_bank.secrets.choice', side_effect=choose):
            question = draw_question(previous_question_ids=history)
        self.assertEqual(len(seen_candidates), 10)
        self.assertNotIn('ppt_ch07_01', seen_candidates)
        self.assertNotIn('ppt_ch08_02', seen_candidates)

    def test_every_supplied_chapter_has_two_source_bound_simple_questions(self):
        bank = load_bank()
        self.assertEqual([c['number'] for c in bank['chapters']], [2, 3, 6, 7, 8, 9])
        pairs = [(c, q) for c in bank['chapters'] for q in c['questions']]
        self.assertEqual(len(pairs), 12)
        for chapter, item in pairs:
            with self.subTest(question=item['id']), patch('backend.app.services.classroom_bank.secrets.choice', return_value=(chapter, item)):
                question = draw_question()
                Question.model_validate(question)
                self.assertEqual(question['question'], item['question'])
                self.assertEqual(question['category'], 'theory')
                self.assertFalse(question['report_context'])
                self.assertIsNone(question['reflection_follow_up'])
                self.assertLessEqual(len(question['question']), 85)
                self.assertEqual(len(chapter['source_sha256']), 64)
                self.assertTrue(all(isinstance(p, int) and p > 0 for p in item['pages']))

    def test_round_draw_is_saved_once_and_new_snapshot_draws_independently(self):
        bank = load_bank()
        first = (bank['chapters'][0], bank['chapters'][0]['questions'][0])
        last = (bank['chapters'][-1], bank['chapters'][-1]['questions'][-1])
        source = validate_analysis(submission(2), SPEC, 'all')
        before = deepcopy(source)
        with patch('backend.app.services.classroom_bank.secrets.choice', side_effect=[first, last]) as choose:
            a = with_classroom_question(analysis_snapshot(source))
            self.assertIs(with_classroom_question(a), a)
            a['voice_transcript'] = [{'role': 'student', 'text': '上一轮的答案'}]
            b = with_classroom_question(analysis_snapshot(a))
        self.assertEqual(choose.call_count, 2)
        self.assertEqual(a['question_plan'][0]['id'], 'ppt_ch02_01')
        self.assertEqual(b['question_plan'][0]['id'], 'ppt_ch09_02')
        self.assertEqual(b['classroom_check']['question_id'], 'ppt_ch09_02')
        self.assertEqual(a['question_plan'][1:], source['question_plan'])
        self.assertEqual(b['question_plan'][1:], source['question_plan'])
        self.assertNotIn('voice_transcript', b)
        self.assertEqual(source, before)
        legacy = dict(source, interview_policy=dict(plan_version=9))
        self.assertIs(with_classroom_question(legacy), legacy)

    def test_v9_migration_removes_theory_slots_without_rewriting_verified_report_questions(self):
        old_spec = dict(SPEC, interview=dict(SPEC['interview'], plan_version=10))
        source = validate_analysis(submission(2), old_spec, 'all')
        source['interview_policy'] = dict(source['interview_policy'], plan_version=9)
        old = []
        for stage in ('phase1', 'phase2'):
            retained = [deepcopy(q) for q in source['question_plan'] if q['stage_id'] == stage]
            retained[0]['question'] = '人工确认的通俗方法问题，为什么这样做？'
            retained[0]['report_context']['report_summary'] = '保留人工核实的原始证据'
            old.extend(retained)
            old.append(Question(id=f'report_{stage}_5', stage_id=stage, category='theory',
                focus='原理', interview_focus='theory', question='原来的第三道原理题？').model_dump())
        source['question_plan'] = old
        before = deepcopy(source)
        with patch('openai.OpenAI', side_effect=AssertionError('不得重新分析')):
            migrated = migrate_analysis(source, SPEC, course_name='编译', previous_spec=SPEC,
                previous_stage='all', previous_requirements='旧规则')
        self.assertEqual(source, before)
        self.assertEqual(len(migrated['question_plan']), 2)
        for q in migrated['question_plan']:
            original = next(item for item in old if item['id'] == q['id'])
            for key in ('question', 'report_context', 'question_type', 'options'):
                self.assertEqual(q[key], original[key])
        self.assertEqual(migrated['stage_assessments'], source['stage_assessments'])
        self.assertEqual(migrated['interview_policy']['plan_version'], 11)

    async def test_classroom_question_is_first_and_has_separate_counts_and_evidence(self):
        analysis = with_classroom_question(validate_analysis(submission(2), SPEC, 'all'))
        reply = CoachingReply(feedback='你说清楚了这一步的作用。', understanding='clear', support='none')
        coach = SimpleNamespace(respond=AsyncMock(return_value=reply))
        lesson = ConversationalInterview(analysis['question_plan'], coach, analysis)
        opening = lesson.start()
        self.assertIn('课堂知识检查', opening)
        self.assertEqual(lesson.progress()['total_main_questions'], 2)
        self.assertEqual(lesson.progress()['main_questions_asked'], 0)
        self.assertEqual(lesson.progress()['classroom_questions_asked'], 1)
        self.assertEqual(lesson.progress()['question_source'], 'classroom')
        while await lesson.answer_interactively('我用自己的例子说明这一步怎样处理，再核对预期和结果') is not None:
            pass
        self.assertEqual(lesson.main_questions_asked, 2)
        self.assertEqual(lesson.classroom_questions_asked, 1)
        events = lesson.answer_events
        self.assertEqual(len([e for e in events if e['stage_id'] == 'classroom']), 1)
        self.assertEqual(len([e for e in events if e['category'] == 'ai_experience']), 1)
        records = [dict(id=f'r{i}', question=e['question'], answer=e['answer']) for i,e in enumerate(events)]
        analysis['interview_evidence'] = [dict(e, record_id=r['id']) for e,r in zip(events, records)]
        self.assertEqual(component_record_ids(analysis, lesson.plan, records, {}, 'theory'), {'r0'})
        self.assertNotIn('r0', component_record_ids(analysis, lesson.plan, records, {}, 'code_familiarity'))
        self.assertNotIn('r0', component_record_ids(analysis, lesson.plan, records, {}, 'reflection'))
        self.assertTrue(all(c['answered'] for c in recorded_coverage(analysis, records)))

    async def test_unknown_classroom_answer_is_guided_then_advances_without_more_classroom_questions(self):
        analysis = with_classroom_question(validate_analysis(submission(1), SPEC, 'all'))
        async def respond(**kwargs):
            return DialogueCoach.fallback(kwargs['question'], kwargs['history'], kwargs['interactions'], kwargs['must_advance'])
        lesson = ConversationalInterview(analysis['question_plan'], SimpleNamespace(respond=respond), analysis)
        lesson.start()
        for _ in range(2):
            self.assertIsNotNone(await lesson.answer_interactively('我不知道'))
            self.assertEqual(lesson.progress()['question_source'], 'classroom')
        self.assertIsNotNone(await lesson.answer_interactively('我还是不知道'))
        self.assertEqual(lesson.progress()['question_source'], 'report')
        self.assertEqual(lesson.main_questions_asked, 1)
        self.assertEqual(lesson.classroom_questions_asked, 1)
        self.assertTrue(all(e['category'] == 'theory' for e in lesson.answer_events))
        self.assertEqual(lesson.answer_events[1]['assistance'], 'hint')

    def test_classroom_coaching_and_summary_receive_reference_not_student_implementation_claims(self):
        analysis = with_classroom_question(validate_analysis(submission(1), SPEC, 'all'))
        analysis['file_reviews'] = [{'file': 'alice-secret.c', 'findings': []}]
        question = analysis['question_plan'][0]
        evidence = coaching_evidence(question, analysis)
        prompt = build_coaching_prompt(question=question, evidence=evidence, interactions=0, must_advance=False)
        self.assertIn(question['classroom_context']['reference_answer'], prompt)
        self.assertIn('不要开场就念参考答案', prompt)
        self.assertIn('不把课件内容冒充该学生报告', prompt)
        self.assertNotIn('alice-secret.c', prompt)
        context = summary_context(analysis, [])
        self.assertEqual(context['question_catalog'][0]['classroom_context'], question['classroom_context'])


if __name__ == '__main__':
    unittest.main()
