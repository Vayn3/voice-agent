"""Regression cases from actual teacher utterances with stock cues or two asks."""
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
import json

from backend.app.models import SystemConfigIn
from backend.app.services.assessment import render_choice, validate_analysis
from backend.app.services.conversational_interview import ConversationalInterview
from backend.app.services.dialogue_coach import CoachingReply, DialogueCoach
from backend.app.services.spoken_turns import feedback_statements, one_question
from backend.app.services.method_questions import BANK, method_candidate, refresh_saved_guidance
from test_compiler_progress import SPEC, submission


class DialogueTurnTests(unittest.IsolatedAsyncioTestCase):
    async def test_unused_detailed_question_does_not_downgrade_a_clear_answer_to_fallback(self):
        coach = DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        payload = dict(feedback='名字和类型放在一起，后面就能按名字找到。',
            question='你能举一个最简单的例子，并解释结构体字段如何存放吗？', understanding='clear', support='none')
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        with patch.object(coach.client.chat.completions,'create',AsyncMock(return_value=response)):
            result = await coach.respond(question=dict(task_id='p2-symbols',question='怎样记住变量信息？',learning_goal='记下信息便于查找。'),
                history=[dict(role='user',content='我把名字和类型一起保存，用到时按名字查找')],evidence='',interactions=0,must_advance=False)
        await coach.close()
        self.assertEqual(result.source, 'model')
        self.assertEqual(result.understanding, 'clear')
        self.assertEqual(result.question, '')

    def test_feedback_never_keeps_an_embedded_question_before_the_next_main(self):
        for text in [
            '你说得很对，结果对不代表过程对。既然可能漏掉错误，你觉得保留什么最有帮助？',
            '没太明白你的意思，你是想让我打字演示，还是在尝试输入答案？',
            '先看处理顺序。请你说说为什么这样设计。',
            '你提到“中间结果”，这可以让两边分开处理。',
        ]:
            cleaned = feedback_statements(text)
            self.assertNotIn('？', cleaned)
            self.assertNotIn('请你说说', cleaned)
            self.assertNotIn('你提到', cleaned)
        self.assertEqual(feedback_statements('结果对不代表过程对。你觉得为什么？'), '结果对不代表过程对。')

    def test_one_question_keeps_a_single_binary_choice_and_trims_separate_requests(self):
        for text, expected in [
            ('这一步是什么？为什么要这样？', '这一步是什么？'),
            ('这一步是什么，为什么要这样？', '这一步是什么？'),
            ('它主要记什么，有什么用？', '它主要记什么？'),
            ('你怎么处理这一步，另外你怎么验证？', '你怎么处理这一步？'),
            ('先解释你的设计，再说明它的不足？', '先解释你的设计？'),
            ('如果你知道这一步输出什么，下一步该怎么用它？', '如果你知道这一步输出什么，下一步该怎么用它？'),
            ('一个变量在程序里可能出现多次。再次遇到这个名字时，你怎么找到它的类型？', '一个变量在程序里可能出现多次。再次遇到这个名字时，你怎么找到它的类型？'),
            ('你是先看结构，还是先看顺序？', '你是先看结构，还是先看顺序？'),
            ('如果名字换了，哪部分会变化？', '如果名字换了，哪部分会变化？'),
        ]:
            self.assertEqual(one_question(text), expected)
        cue = render_choice(dict(question='先看哪一点？', options=['含义', '顺序']))
        self.assertEqual(one_question(cue), cue)

    async def test_transition_and_reflection_do_not_carry_over_the_model_extra_question(self):
        data = validate_analysis(submission(2), SPEC, 'all')
        reply = CoachingReply(feedback='结果还要看过程。你觉得先检查什么？', question='为什么这样设计？',
            understanding='clear', support='none')
        lesson = ConversationalInterview(data['question_plan'], SimpleNamespace(respond=AsyncMock(return_value=reply)), data)
        lesson.start()
        next_main = await lesson.answer_interactively('我先区分这些词，再交给后面检查组合关系')
        self.assertEqual(next_main.count('？'), 1)
        self.assertNotIn('你觉得先检查什么', next_main)
        reflection = await lesson.answer_interactively('我会先检查各部分能不能按原来的规则组合')
        self.assertEqual(reflection.count('？'), 1)
        self.assertIn(data['question_plan'][-1]['reflection_follow_up'], reflection)

    async def test_model_feedback_is_cleaned_without_throwing_away_the_useful_response(self):
        coach = DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        question = dict(id='q', task_id='p1-lexer', question='你如何分清名字和数字？', learning_goal='先认出词。')
        payload = dict(feedback='你提到名字和数字，分类关系说明白了。你要举个例子吗？',
            question='你按什么来区分？为什么？', understanding='partial', support='none')
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        with patch.object(coach.client.chat.completions, 'create', AsyncMock(return_value=response)):
            result = await coach.respond(question=question, history=[dict(role='user', content='我按字符区分')],
                evidence='', interactions=0, must_advance=False)
        await coach.close()
        self.assertEqual(result.source, 'model')
        self.assertEqual(result.feedback, '分类关系说明白了。')
        self.assertEqual(result.question, '你按什么来区分？')

    async def test_recent_spoken_turns_cross_main_boundaries_to_reduce_repetition(self):
        coach = DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        coach.remember_teacher_turn('上一题已经比较过先后顺序。')
        payload = dict(feedback='这次先看分类依据。', question='你按什么区分？', understanding='partial', support='none')
        response = SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        with patch.object(coach.client.chat.completions, 'create', AsyncMock(return_value=response)) as create:
            await coach.respond(question=dict(id='q', question='怎么区分？'), history=[dict(role='user',content='我按特征来分')],
                evidence='', interactions=0, must_advance=False)
        await coach.close()
        self.assertIn('上一题已经比较过先后顺序', create.call_args.kwargs['messages'][0]['content'])

    def test_fallback_uses_current_topic_instead_of_stock_quotes_and_example_requests(self):
        prompts = set()
        for task_id in BANK:
            question = dict(task_id=task_id, learning_goal=BANK[task_id][2])
            reply = DialogueCoach.fallback(question, [dict(role='user',content='这一步我只说清了一部分')], 0, False)
            self.assertNotIn('你提到', reply.feedback + reply.question)
            self.assertNotIn('举', reply.question)
            self.assertNotIn('例子', reply.question)
            self.assertEqual(reply.question.count('？'), 1)
            prompts.add(reply.question)
            closing = DialogueCoach.fallback(question, [dict(role='user',content='我不知道')], 2, True)
            self.assertEqual(closing.question, '')
            self.assertNotIn('找一个最简单的例子', closing.feedback)
            self.assertNotIn('？', closing.feedback)
        self.assertGreaterEqual(len(prompts), 10)

    def test_saved_generic_cues_are_replaced_without_reanalyzing_or_rewriting_the_report(self):
        old_spec = dict(SPEC, interview=dict(SPEC['interview'], plan_version=10))
        data = validate_analysis(submission(2), old_spec, 'all')
        q = next(q for q in data['question_plan'] if q['interview_focus'] == 'gap')
        q['question'] = '少了一个括号，你会怎么帮人找到问题？'
        q['options'] = ['先试一个很小的例子', '先按步骤讲清自己的想法']
        q['guidance_choices'][0]['options'] = q['options']
        updated = refresh_saved_guidance(data)
        self.assertEqual(updated['stage_assessments'], data['stage_assessments'])
        self.assertEqual(updated['stage_progress'], data['stage_progress'])
        for before, after in zip(data['question_plan'], updated['question_plan']):
            self.assertTrue(after['question'].endswith(before['question']))
            for key in ('id', 'report_context', 'category', 'reflection_follow_up'):
                self.assertEqual(before[key], after[key])
        revised = next(item for item in updated['question_plan'] if item['id'] == q['id'])
        self.assertIn('编译器还要检查', revised['question'])
        self.assertEqual(one_question(revised['question']), revised['question'])
        self.assertNotIn('先试一个很小的例子', json.dumps(updated['question_plan'],ensure_ascii=False))
        self.assertIs(refresh_saved_guidance(updated), updated)


if __name__ == '__main__':
    unittest.main()
