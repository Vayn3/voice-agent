"""A report defense must stay attached to this student's actual evidence."""
import copy
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from backend.app.models import SystemConfigIn
from backend.app.services.assessment import validate_analysis
from backend.app.services.conversational_interview import ConversationalInterview
from backend.app.services.prompt_templates import build_coaching_prompt
from backend.app.services.report_interview import refine_report_plan
from test_compiler_progress import SPEC, submission


def report_only():
    data=submission(0)
    for stage in data['stage_assessments']:
        for task in stage['tasks']:
            if any(t['id']==task['task_id'] and t.get('core') for s in SPEC['stages'] for t in s['tasks']):
                task.update(status='insufficient_evidence',score=0,implementation_details='报告描述采用分层结构处理输入，但未提供独立源码和运行输出。',
                            evidence=['report.docx:设计章节'],strengths=['处理层次划分清楚'],weaknesses=['边界输入未提供独立验证'])
    return data


class ReportInterviewTests(unittest.TestCase):
    def test_report_claims_are_discussable_without_becoming_verified_progress(self):
        result=validate_analysis(report_only(),SPEC,'all')
        self.assertEqual(result['stage_progress']['stage_index'],0)
        self.assertEqual(result['stage_progress']['baseline_score'],0)
        self.assertEqual(len(result['question_plan']),1)
        self.assertEqual({q['stage_id'] for q in result['question_plan']},{'phase1'})
        for stage in SPEC['stages'][:1]:
            questions=[q for q in result['question_plan'] if q['stage_id']==stage['id']]
            self.assertEqual([q['interview_focus'] for q in questions],['design'])
            self.assertEqual(sum(q['category']=='implementation' for q in questions),1)
            self.assertEqual(sum(q['category']=='theory' for q in questions),0)
            for q in questions:
                self.assertTrue(q['report_context']['source_refs'])
                self.assertEqual(q['report_context']['evidence_basis'],'reported_design')

    def test_unmentioned_and_explicitly_missing_stages_are_not_invented(self):
        data=report_only()
        for stage in data['stage_assessments'][1:]:
            for task in stage['tasks']:task.update(status='missing',score=0,implementation_details='尚未实现',evidence=[])
        result=validate_analysis(data,SPEC,'all')
        self.assertEqual({q['stage_id'] for q in result['question_plan']},{'phase1'})
        self.assertEqual(len(result['question_plan']),1)

    def test_followups_receive_real_design_strength_gap_and_test_not_other_students(self):
        data=report_only()
        a=validate_analysis(data,SPEC,'all')
        a['file_reviews']=[dict(file='alice.docx',findings=[dict(task_id='p1-lexer',
            implementation_details='Alice用前缀树识别名字',strengths=['共享前缀节省重复判断'],
            weaknesses=['最长名字的边界尚未测试'],tests=['ALICE_LONG_IDENTIFIER'],evidence=['alice.docx:3.2'])])]
        from backend.app.services.assessment import compiler_question_plan
        a['question_plan']=compiler_question_plan(a,SPEC)
        q=next(q for q in a['question_plan'] if q['task_id']=='p1-lexer')
        lesson=ConversationalInterview(a['question_plan'],None,a)
        context=lesson._evidence(q)
        prompt=build_coaching_prompt(question=q,evidence=context,interactions=0,must_advance=False)
        self.assertIn('Alice用前缀树识别名字',prompt)
        self.assertIn('共享前缀',prompt)
        self.assertIn('最长名字',prompt)
        self.assertNotIn('ALICE_LONG_IDENTIFIER',prompt)
        self.assertNotIn('alice.docx:3.2',prompt)
        self.assertNotIn('bob.docx',prompt)
        self.assertIn('不转成一串通用概念题',prompt)

    def test_cached_wording_cannot_change_topics_scope_or_source_evidence(self):
        analysis=validate_analysis(report_only(),SPEC,'all');before=copy.deepcopy(analysis)
        entries=[dict(id=q['id'],question='报告采用分层结构处理输入，你为什么作出这个选择？',options=q['options'],
                      correct_option=q['correct_option'],category='invented',report_context={'source_refs':['invented.py']})
                 for q in analysis['question_plan'] if q['interview_focus'] in {'design','gap','theory'}]
        response=SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',message=SimpleNamespace(content=json.dumps({'questions':entries})))])
        client=MagicMock();client.__enter__.return_value=client;client.chat.completions.create.return_value=response
        with patch('openai.OpenAI',return_value=client):
            prepared=refine_report_plan(analysis,SystemConfigIn(dashscope_api_key='test-only'))
            self.assertEqual(prepared['_interview_plan_generation']['status'],'model')
            self.assertIs(refine_report_plan(prepared,SystemConfigIn(dashscope_api_key='test-only')),prepared)
        self.assertEqual(client.chat.completions.create.call_count,1)
        self.assertEqual(analysis,before)
        for old,new in zip(analysis['question_plan'],prepared['question_plan']):
            for key in ['id','category','stage_id','interview_focus','report_context','evidence_hint','question_type']:
                self.assertEqual(old[key],new[key])
        self.assertEqual(prepared['stage_progress'],analysis['stage_progress'])

    def test_invalid_generated_plan_falls_back_to_complete_report_topics(self):
        analysis=validate_analysis(report_only(),SPEC,'all')
        client=MagicMock();client.__enter__.return_value=client
        client.chat.completions.create.return_value=SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',
            message=SimpleNamespace(content='{"questions":[{"id":"invented"}]}'))])
        with patch('openai.OpenAI',return_value=client):
            result=refine_report_plan(analysis,SystemConfigIn(dashscope_api_key='test-only'))
        self.assertEqual(result['_interview_plan_generation']['status'],'fallback')
        self.assertEqual(result['question_plan'],analysis['question_plan'])

    def test_report_reasoning_choices_cannot_acquire_a_fixed_answer_key(self):
        analysis=validate_analysis(submission(2),SPEC,'all')
        editable=[q for q in analysis['question_plan'] if q['interview_focus'] in {'design','gap','theory'}]
        entries=[dict(id=q['id'],question='你报告分层处理输入，这样设计主要想解决什么问题？',
            options=q['options'],correct_option=None) for q in editable]
        choice=next(q for q in editable if q['question_type']=='choice')
        next(e for e in entries if e['id']==choice['id'])['correct_option']='A'
        client=MagicMock();client.__enter__.return_value=client
        client.chat.completions.create.return_value=SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',
            message=SimpleNamespace(content=json.dumps({'questions':entries})))])
        with patch('openai.OpenAI',return_value=client):
            result=refine_report_plan(analysis,SystemConfigIn(dashscope_api_key='test-only'))
        self.assertIn(choice['id'],result['_interview_plan_generation']['rejected_question_ids'])
        saved=next(q for q in result['question_plan'] if q['id']==choice['id'])
        self.assertIsNone(saved['correct_option'])

    def test_one_overly_detailed_question_does_not_discard_other_report_questions(self):
        analysis=validate_analysis(submission(2),SPEC,'all')
        editable=[q for q in analysis['question_plan'] if q['interview_focus'] in {'design','gap','theory'}]
        entries=[dict(id=q['id'],question='你报告分层处理输入，这样设计主要想避免哪种混淆？',
                      options=q['options'],correct_option=q['correct_option']) for q in editable]
        entries[0]['question']='请解释NewTemp的命名算法和生成机制是什么？'
        client=MagicMock();client.__enter__.return_value=client
        client.chat.completions.create.return_value=SimpleNamespace(choices=[SimpleNamespace(finish_reason='stop',
            message=SimpleNamespace(content=json.dumps({'questions':entries})))])
        with patch('openai.OpenAI',return_value=client):
            result=refine_report_plan(analysis,SystemConfigIn(dashscope_api_key='test-only'))
        self.assertEqual(result['_interview_plan_generation']['status'],'model_with_fallback')
        self.assertEqual(result['_interview_plan_generation']['rejected_question_ids'],[editable[0]['id']])
        self.assertEqual(result['question_plan'][0],analysis['question_plan'][0])
        self.assertIn('分层处理输入',result['question_plan'][1]['question'])
        self.assertTrue(result['question_plan'][-1]['reflection_follow_up'])


if __name__=='__main__':unittest.main()
