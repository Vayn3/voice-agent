"""Prompt projections remove redundant transport data without weakening evidence."""
import copy
import json
from pathlib import Path
from unittest.mock import patch
import unittest

from backend.app.models import SystemConfigIn
from backend.app.services.assessment import validate_analysis
from backend.app.services.dashscope_analyzer import summarize_voice_qa
from backend.app.services.prompt_context import coaching_evidence, recorded_coverage, rubric_stages, summary_context
from backend.app.services.prompt_templates import build_coaching_prompt, build_voice_qa_summary_prompt
from test_compiler_progress import SPEC, submission


class PromptContextTests(unittest.TestCase):
    def test_summary_contains_one_canonical_answer_and_no_hosting_material(self):
        analysis = validate_analysis(submission(4), SPEC, 'all')
        question = analysis['question_plan'][0]
        answer = 'CANONICAL_ANSWER_学生自己的完整说明，不能截掉末尾。' * 100
        records = [dict(id='record_real', question='ACTUAL_TEACHER_先核对这一处设计。', answer=answer)]
        analysis['interview_evidence'] = [dict(record_id='record_real', question_id=question['id'],
            category=question['category'], kind='dialogue', assistance='hint', guidance_level=1,
            question='STALE_EVENT_QUESTION', answer='STALE_EVENT_ANSWER')]
        for q in analysis['question_plan']:
            q['report_context']['caution'] = 'REDUNDANT_HOST_CONTEXT' * 100
            q['guidance_choices'][0]['question'] = 'UNUSED_HINT_TEMPLATE'
        analysis.update(voice_transcript=[dict(text=answer)], _voice_error='OLD_RUNTIME_ERROR',
                        final_assessment={'summary': 'OLD_SCORE'}, voice_interview={'record_ids': ['record_real']})
        before = copy.deepcopy(analysis)
        projected = summary_context(analysis, records)
        wire = json.dumps(projected, ensure_ascii=False)
        self.assertEqual(projected['answers'][0]['answer'], answer)
        self.assertEqual(wire.count('ACTUAL_TEACHER_'), 1)
        self.assertEqual(wire.count('CANONICAL_ANSWER_'), 100)
        self.assertEqual(projected['answers'][0]['assistance'], 'hint')
        self.assertEqual(projected['answers'][0]['question_id'], question['id'])
        for omitted in ['REDUNDANT_HOST_CONTEXT', 'UNUSED_HINT_TEMPLATE', 'STALE_EVENT_', 'OLD_SCORE', 'OLD_RUNTIME_ERROR']:
            self.assertNotIn(omitted, wire)
        self.assertEqual([q['id'] for q in projected['question_catalog']], [q['id'] for q in analysis['question_plan']])
        self.assertEqual(analysis, before)

    def test_task_verdicts_and_unique_tests_are_kept_without_raw_review_repetition(self):
        analysis = validate_analysis(submission(1), SPEC, 'all')
        task = analysis['stage_assessments'][0]['tasks'][0]
        task['implementation_details'] = '完整任务结论' * 2000 + 'TASK_TAIL'
        analysis['file_reviews'] = [dict(file='lex.l', findings=[dict(task_id=task['task_id'],
            implementation_details='RAW_REVIEW_ONLY', tests=['abc_1 -> ID', 'abc_1 -> ID'])])]
        result = summary_context(analysis, [])['assignment']
        projected_task = result['stage_assessments'][0]['tasks'][0]
        self.assertEqual(projected_task['implementation_details'], task['implementation_details'])
        self.assertEqual(projected_task['evidence'], task['evidence'])
        self.assertEqual(projected_task['test_evidence'], ['abc_1 -> ID'])
        self.assertNotIn('RAW_REVIEW_ONLY', json.dumps(result))
        legacy = summary_context(dict(file_reviews=analysis['file_reviews']), [])
        self.assertEqual(legacy['assignment']['file_reviews'], analysis['file_reviews'])

    def test_rubric_keeps_every_requirement_but_removes_migration_and_interview_metadata(self):
        result = rubric_stages(SPEC['stages'])
        self.assertEqual(len(result), 4)
        for original, projected in zip(SPEC['stages'], result):
            self.assertEqual([t['requirement'] for t in projected['tasks']], [t['requirement'] for t in original['tasks']])
            self.assertEqual([t['id'] for t in projected['tasks']], [t['id'] for t in original['tasks']])
        self.assertNotIn('legacy_ids', json.dumps(result))
        self.assertNotIn('oral_focus', json.dumps(result))

    def test_summary_uses_real_dimension_ids_and_does_not_require_old_file_reviews(self):
        from backend.app.services.classroom_bank import with_classroom_question
        analysis = validate_analysis(submission(1), SPEC, 'all')
        analysis = with_classroom_question(analysis)
        q = next(q for q in analysis['question_plan'] if q['category'] == 'theory')
        records = [dict(id='theory_real_id', question=q['question'], answer='这是我的实际回答')]
        analysis['interview_evidence'] = [dict(record_id='theory_real_id', question_id=q['id'], category='theory')]
        prompt = build_voice_qa_summary_prompt(student_name='验收', course_name='编译', assignment_name='作业',
            assignment_requirements='REDUNDANT_TASKBOOK_HOST_RULE', report_analysis=json.dumps(analysis), qa_records=json.dumps(records))
        self.assertIn('"reflection":[]', prompt)
        self.assertIn('"theory":["theory_real_id"]', prompt)
        self.assertIn('"theory":{"score":0,"assessment_status":"assessed"', prompt)
        self.assertIn('"reflection":{"score":null,"assessment_status":"not_assessed"', prompt)
        self.assertNotIn('REDUNDANT_TASKBOOK_HOST_RULE', prompt)
        with patch('backend.app.services.dashscope_analyzer.analyze_report_file') as recovery, \
             patch('backend.app.services.dashscope_analyzer._client'), \
             patch('backend.app.services.dashscope_analyzer._json_completion', return_value={'ok': True}):
            self.assertEqual(summarize_voice_qa(file_path=Path('unused.pdf'), student_name='验收', course_name='编译',
                assignment_name='作业', report_analysis=analysis, qa_records=records, config=SystemConfigIn()), {'ok': True})
        recovery.assert_not_called()

    def test_coaching_keeps_specific_facts_once_and_allows_natural_followups(self):
        q = dict(focus='设计取舍', interview_focus='design', question_type='choice', choice_evaluation='reasoning',
            correct_option=None, report_context=dict(task_title='词法分析', implementation_details='ACTUAL_DESIGN',
                report_summary='REPEATED_PARAPHRASE', observation='ACTUAL_DESIGN', strengths=['真实优点'],
                weaknesses=['尚未核实的边界'], tests=['具体样例'], source_refs=['report:3.2'], caution='REDUNDANT_CAUTION'))
        evidence = coaching_evidence(q, {})
        prompt = build_coaching_prompt(question=q, evidence=evidence, interactions=1, must_advance=False)
        self.assertEqual(prompt.count('ACTUAL_DESIGN'), 1)
        self.assertIn('根据学生的真实回答决定怎么接话', prompt)
        self.assertIn('无唯一答案', prompt)
        self.assertIn('具体样例', prompt)
        self.assertNotIn('REPEATED_PARAPHRASE', prompt)
        self.assertNotIn('REDUNDANT_CAUTION', prompt)
        ai = coaching_evidence(dict(q, interview_focus='ai_reflection'), {})
        self.assertNotIn('ACTUAL_DESIGN', ai)
        self.assertNotIn('REPEATED_PARAPHRASE', ai)
        self.assertIn('词法分析', ai)

    def test_compiler_synthesis_can_leave_question_generation_to_its_own_step(self):
        data = submission(3)
        data['question_plan'] = []
        analysis = validate_analysis(data, SPEC, 'all')
        self.assertEqual(len(analysis['question_plan']), 3)
        self.assertEqual(analysis['stage_progress']['baseline_score'], 90)

    def test_recorded_coverage_keeps_unknown_answers_and_rejects_cross_question_reuse(self):
        analysis = dict(question_plan=[dict(id='q1'),dict(id='q2')], interview_evidence=[
            dict(record_id='r1',question_id='q1'), dict(record_id='missing_record',question_id='q2')])
        records = [dict(id='r1',question='主问题后的提示',answer='我不知道')]
        self.assertEqual(recorded_coverage(analysis,records),[
            dict(question_id='q1',answered=True,record_ids=['r1']),dict(question_id='q2',answered=False,record_ids=[])])
        analysis['interview_evidence'].append(dict(record_id='r1',question_id='q2'))
        with self.assertRaisesRegex(ValueError,'关联不合法'):
            recorded_coverage(analysis,records)
        self.assertIsNone(recorded_coverage(dict(question_plan=analysis['question_plan']),records))
