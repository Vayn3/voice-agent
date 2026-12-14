import asyncio
import json
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from backend.app import main
from backend.app.models import SystemConfigIn
from backend.app.services.assessment import independent_answer
from backend.app.services.conversational_interview import ConversationalInterview
from backend.app.services.dialogue_coach import CoachingReply, DialogueCoach


PLAN = [dict(id="lex", stage_id="phase1", task_id="p1-lexer", stage_name="阶段一", category="theory",
             question="词法分析这一环节主要做什么？", guidance_choices=[])]


def reply(level="clear", support="none"):
    return CoachingReply(feedback="先识别记号这一点已经说清楚了。", question="如果换一个变量名，输出的哪部分会变化？",
                         understanding=level, support=support)


class ConversationalInterviewTests(unittest.IsolatedAsyncioTestCase):
    async def test_clear_method_explanation_can_receive_feedback_without_another_question(self):
        coach=DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        question=dict(PLAN[0],learning_goal='先把每个词认清楚。')
        payload=dict(feedback='你说清楚了先认词再交给后面处理的顺序。',question='',understanding='clear',support='none')
        response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(payload)))])
        with patch.object(coach.client.chat.completions,'create',AsyncMock(return_value=response)):
            result=await coach.respond(question=question,history=[dict(role='user',content='我先把每个词认出来，再交给后面看它们的关系')],evidence='',interactions=0,must_advance=False)
        await coach.close()
        self.assertEqual(result.source,'model')
        self.assertEqual(result.question,'')
        lesson=ConversationalInterview([question],SimpleNamespace(respond=AsyncMock(return_value=result)),
            dict(interview_policy=dict(min_dialogue_rounds=0,max_dialogue_rounds=2)))
        lesson.start()
        self.assertIsNone(await lesson.answer_interactively('我先把每个词认出来，再交给后面看它们的关系'))
        self.assertEqual(lesson.follow_up_questions_asked,0)

    async def test_plain_learning_stops_after_two_guiding_rounds_when_student_is_unsure(self):
        from test_compiler_progress import SPEC,submission
        from backend.app.services.assessment import validate_analysis
        analysis=validate_analysis(submission(1),SPEC,'all')
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply('unclear','hint')))
        lesson=ConversationalInterview(analysis['question_plan'][:1],coach,analysis)
        lesson.start()
        self.assertIsNotNone(await lesson.answer_interactively('我不知道'))
        self.assertIsNotNone(await lesson.answer_interactively('我不太会'))
        self.assertIsNone(await lesson.answer_interactively('还是不清楚'))
        self.assertEqual(lesson.main_questions_asked,1)
        self.assertEqual(lesson.follow_up_questions_asked,2)
        self.assertEqual(lesson.progress()['max_dialogue_rounds'],2)

    async def test_a_choice_still_needs_a_simple_reason(self):
        from test_compiler_progress import SPEC,submission
        from backend.app.services.assessment import validate_analysis
        analysis=validate_analysis(submission(2),SPEC,'all')
        question=next(q for q in analysis['question_plan'] if q['question_type']=='choice')
        question=dict(question, reflection_follow_up=None)
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply()))
        lesson=ConversationalInterview([question],coach,analysis)
        lesson.start()
        self.assertIsNotNone(await lesson.answer_interactively('选A'))
        self.assertIsNone(await lesson.answer_interactively('因为我想先用最简单的例子把每步的作用想清楚'))
        self.assertEqual(lesson.follow_up_questions_asked,1)

    async def test_method_learning_rejects_code_details_even_inside_feedback(self):
        from backend.app.services.method_questions import CODE_DETAIL
        coach=DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        question=dict(PLAN[0],learning_goal='先认出每个词，再看它们怎么组合。')
        bad=reply().model_dump(exclude={'source'})
        bad['feedback']='你还需要回想结构体字段怎样传给下一个函数。'
        response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(bad)))])
        with patch.object(coach.client.chat.completions,'create',AsyncMock(return_value=response)):
            result=await coach.respond(question=question,history=[dict(role='user',content='这里我不太清楚')],evidence='',interactions=0,must_advance=False)
        await coach.close()
        self.assertEqual(result.source,'fallback')
        self.assertFalse(CODE_DETAIL.search(result.feedback+result.question))

    async def test_two_completed_stages_end_after_two_clear_mains_without_forced_followups(self):
        from test_compiler_progress import SPEC,submission
        from backend.app.services.assessment import validate_analysis,component_record_ids
        analysis=validate_analysis(submission(2),SPEC,'all')
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply()))
        lesson=ConversationalInterview(analysis['question_plan'],coach,analysis)
        lesson.start()
        answer = '我先用自己的样例核对处理结果，再修改不符合预期的部分'
        self.assertIsNotNone(await lesson.answer_interactively(answer))
        self.assertIn('最后一个问题', await lesson.answer_interactively(answer))
        self.assertIsNone(await lesson.answer_interactively('我不清楚。'))
        self.assertEqual(lesson.main_questions_asked,2)
        self.assertEqual(lesson.follow_up_questions_asked,1)
        self.assertEqual(lesson.index,2)
        self.assertEqual({e['stage_id'] for e in lesson.answer_events},{'phase1','phase2'})
        reflections=[e for e in lesson.answer_events if e['category']=='ai_experience']
        self.assertEqual(len(reflections),1)
        self.assertEqual(reflections[0]['kind'],'dialogue')
        self.assertIn(analysis['question_plan'][-1]['reflection_follow_up'], reflections[0]['question'])
        self.assertEqual(reflections[0]['answer'], '我不清楚。')
        self.assertEqual(reflections[0]['question_id'],analysis['question_plan'][-1]['id'])
        self.assertEqual(coach.respond.await_count, 2)
        records=[dict(id=f'r{i}',question=e['question'],answer=e['answer']) for i,e in enumerate(lesson.answer_events)]
        analysis['interview_evidence']=[dict(e,record_id=r['id']) for e,r in zip(lesson.answer_events,records)]
        self.assertEqual(component_record_ids(analysis,lesson.plan,records,{},'reflection'),{records[-1]['id']})

    async def test_skipping_last_main_does_not_invent_a_reflection_answer(self):
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply()))
        lesson=ConversationalInterview([dict(PLAN[0],reflection_follow_up='你如何核对AI建议？')],coach,{})
        lesson.start()
        self.assertIsNone(await lesson.answer_interactively('跳过'))
        self.assertEqual(lesson.main_questions_asked,1)
        self.assertEqual(lesson.follow_up_questions_asked,0)
        self.assertFalse(any(e['category']=='ai_experience' for e in lesson.answer_events))

    async def test_report_choice_does_not_grade_a_students_personal_design_as_wrong(self):
        question=dict(PLAN[0],question_type='choice',choice_evaluation='reasoning',
            options=['先补正常输入验证','先补错误输入验证'],correct_option=None,
            report_context={'task_title':'词法分析','source_refs':['report.docx:3.1']})
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply('partial','none')))
        lesson=ConversationalInterview([question],coach,{})
        self.assertIn('重点说说你的理由',lesson.start())
        await lesson.answer_interactively('我选第二项')
        self.assertEqual(lesson.answer_events[0]['selected_option'],'B')
        self.assertIsNone(lesson.answer_events[0]['choice_correct'])
        self.assertFalse(independent_answer(lesson.answer_events[0]))

    async def test_choice_main_reads_options_and_records_selection_then_guides(self):
        question=dict(PLAN[0],question_type='choice',options=['识别名字和数字等记号','直接执行程序'],correct_option='A')
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply()))
        lesson=ConversationalInterview([question],coach,{})
        prompt=lesson.start()
        self.assertIn('A，识别名字和数字等记号',prompt)
        self.assertIn('B，直接执行程序',prompt)
        self.assertNotIn('正确项',prompt)
        self.assertTrue(await lesson.answer_interactively('我选第一个'))
        self.assertTrue(lesson.answer_events[0]['choice_correct'])
        self.assertFalse(independent_answer(lesson.answer_events[0]))
        self.assertEqual(lesson.main_questions_asked,1)
        self.assertEqual(lesson.follow_up_questions_asked,1)

    async def test_clear_answer_still_gets_two_real_followup_exchanges(self):
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply()))
        lesson=ConversationalInterview(PLAN,coach,{})
        lesson.start()
        first=await lesson.answer_interactively("先把输入中的名字和数字识别成记号")
        self.assertIn("先识别记号",first)
        self.assertEqual(lesson.main_questions_asked,1)
        second=await lesson.answer_interactively("换一个变量名只会改变对应的名字文本")
        self.assertTrue(second)
        self.assertEqual(lesson.follow_up_questions_asked,2)
        self.assertIsNone(await lesson.answer_interactively("类型仍然是标识符，再用几个输入检查类型和文字"))
        self.assertEqual(coach.respond.await_count,3)
        self.assertEqual(lesson.main_questions_asked,1)
        self.assertEqual([e["kind"] for e in lesson.answer_events],["main","dialogue","dialogue"])
        self.assertTrue(independent_answer(lesson.answer_events[-1]))

    async def test_unclear_answer_gets_at_most_three_interactions_then_a_real_wrapup(self):
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply("unclear","explanation")))
        lesson=ConversationalInterview(PLAN,coach,{})
        lesson.start()
        for _ in range(3):self.assertIsNotNone(await lesson.answer_interactively("我不知道"))
        self.assertIsNone(await lesson.answer_interactively("还是不知道"))
        self.assertEqual(lesson.follow_up_questions_asked,3)
        self.assertTrue(coach.respond.call_args.kwargs["must_advance"])
        self.assertTrue(lesson.closing_feedback)
        self.assertEqual(lesson.answer_events[-1]["assistance"],"explanation")

    async def test_skip_is_explicit_and_does_not_call_the_model(self):
        coach=SimpleNamespace(respond=AsyncMock())
        lesson=ConversationalInterview(PLAN,coach,{})
        lesson.start()
        self.assertIsNone(await lesson.answer_interactively("请跳过吧"))
        coach.respond.assert_not_called()

    async def test_teacher_explanation_is_not_reclassified_as_student_independent_understanding(self):
        coach=SimpleNamespace(respond=AsyncMock(side_effect=[reply("unclear","explanation"),reply(),reply()]))
        lesson=ConversationalInterview(PLAN,coach,{})
        lesson.start()
        await lesson.answer_interactively("词法分析就是直接把一加二算出三")
        await lesson.answer_interactively("原来先把数字和加号识别成记号，不直接计算")
        await lesson.answer_interactively("我再换一个输入，检查名字和数字的记号分类")
        self.assertTrue(all(not independent_answer(event) for event in lesson.answer_events))
        self.assertEqual(lesson.answer_events[-1]["assistance"],"explanation")

    async def test_exact_student_words_and_previous_teacher_turn_are_used(self):
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply("partial","hint")))
        lesson=ConversationalInterview(PLAN,coach,{})
        lesson.start()
        await lesson.answer_interactively("我以为词法分析直接把一加二算出来")
        history=coach.respond.call_args.kwargs["history"]
        self.assertTrue(any(item["role"]=="user" and "一加二" in item["content"] for item in history))
        self.assertEqual(lesson.progress()["interaction_style"],"socratic")

    async def test_coach_failure_falls_back_without_empty_acknowledgement(self):
        coach=DialogueCoach(SystemConfigIn(dashscope_api_key="test-only"))
        with patch.object(coach.client.chat.completions,"create",AsyncMock(side_effect=RuntimeError("offline"))):
            result=await coach.respond(question=PLAN[0],history=[{"role":"user","content":"我觉得是计算结果"}],
                                       evidence="",interactions=0,must_advance=False)
        await coach.close()
        self.assertEqual(result.source,"fallback")
        self.assertIn("计算结果",result.feedback)
        self.assertTrue(result.question)
        self.assertNotEqual(result.feedback,"好的")

    async def test_ai_reflection_does_not_turn_into_register_algorithm_quiz(self):
        coach=DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        question=dict(PLAN[0],interview_focus='ai_reflection',report_context={'task_title':'寄存器分配'})
        bad=reply().model_dump(exclude={'source'})
        bad['question']='当可用寄存器刚好用完时，哪个变量需要换出？'
        response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(bad)))])
        with patch.object(coach.client.chat.completions,'create',AsyncMock(return_value=response)):
            result=await coach.respond(question=question,history=[dict(role='user',content='我没用AI，对照课件完成')],
                evidence='',interactions=0,must_advance=False)
        await coach.close()
        self.assertEqual(result.source,'fallback')
        self.assertIn('亲自作出',result.question)
        self.assertNotIn('寄存器',result.question)

    async def test_graphical_explanation_is_not_read_as_voice_text(self):
        coach=DialogueCoach(SystemConfigIn(dashscope_api_key='test-only'))
        bad=reply().model_dump(exclude={'source'})
        bad['feedback']='打印图示：根节点\\n├─左节点。'
        response=SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=json.dumps(bad)))])
        with patch.object(coach.client.chat.completions,'create',AsyncMock(return_value=response)):
            result=await coach.respond(question=PLAN[0],history=[dict(role='user',content='我不太懂')],
                evidence='',interactions=0,must_advance=False)
        await coach.close()
        self.assertEqual(result.source,'fallback')
        self.assertNotIn('\\n',result.feedback)
        self.assertNotIn('├',result.feedback)

    def test_fallback_offers_a_small_choice_when_student_requests_an_example(self):
        question=dict(PLAN[0],report_context={'task_title':'语法树'},guidance_choices=[dict(
            question='先看哪种结果更容易检查连接？',options=['带层次的输出','只有节点数量'],correct_option='A')])
        result=DialogueCoach.fallback(question,[dict(role='user',content='这里我还不太清楚，能给个例子吗？')],0,False)
        self.assertEqual(result.understanding,'unclear')
        self.assertIn('没关系',result.feedback)
        self.assertIn('A，带层次的输出',result.question)
        self.assertIn('B，只有节点数量',result.question)

    async def test_bridge_speaks_dynamic_feedback_and_keeps_main_and_dialogue_records(self):
        async def blocked():await asyncio.Event().wait()
        def event(code,payload):return dict(message_type="SERVER_FULL_RESPONSE",event=code,payload_msg=payload)
        responses=[]
        for index in range(3):
            responses.extend([event(350,dict(tts_type="chat_tts_text",reply_id=str(index))),event(359,dict(reply_id=str(index)))])
            if index==0:
                responses.extend([event(451,dict(results=[dict(text='让我想一下')])),event(459,{})])
            responses.extend([event(451,dict(results=[dict(text="我理解先从输入中识别名字和数字")])),event(459,{})])
        responses.extend([event(350,dict(tts_type="chat_tts_text",reply_id="end")),event(359,dict(reply_id="end"))])
        provider=SimpleNamespace(connect=AsyncMock(),say_hello=AsyncMock(),speak_text=AsyncMock(),send_audio=AsyncMock(),
            receive=AsyncMock(side_effect=responses),finish_session=AsyncMock(),finish_connection=AsyncMock(),close=AsyncMock())
        coach=SimpleNamespace(respond=AsyncMock(return_value=reply()),close=AsyncMock())
        ws=SimpleNamespace(accept=AsyncMock(),send_json=AsyncMock(),send_bytes=AsyncMock(),close=AsyncMock(),receive=AsyncMock(side_effect=blocked))
        session=SimpleNamespace(status="completed",student_user_id=None,result=dict(question_plan=PLAN,
            grading_policy={"version":2},interview_policy={"plan_version":4}))
        ids=iter(["main","dialogue1","dialogue2"])
        with patch.object(main.store,"get",return_value=session),patch.object(main.store,"add_qa_record",side_effect=lambda **kw:SimpleNamespace(id=next(ids))),\
             patch.object(main.store,"update_result") as saved,patch.object(main.config_store,"read_private",return_value=SystemConfigIn()),\
             patch.object(main,"RealtimeDialogClient",return_value=provider),patch.object(main,"DialogueCoach",return_value=coach):
            await asyncio.wait_for(main.voice_qa_websocket(ws,"conversation-test"),1)
        self.assertEqual(saved.call_args.args[1]["voice_interview"]["plan_version"],4)
        self.assertEqual(saved.call_args.args[1]["voice_interview"]["main_questions_asked"],1)
        self.assertEqual(saved.call_args.args[1]["voice_interview"]["follow_up_questions_asked"],2)
        self.assertTrue(all("先识别记号" in call.args[0] for call in provider.speak_text.call_args_list))
        self.assertEqual(len(saved.call_args.args[1]["interview_evidence"]),3)
        self.assertTrue(any(call.args[0]["type"]=="thinking" for call in ws.send_json.call_args_list))
        self.assertTrue(any(call.args[0]["type"]=="listening" for call in ws.send_json.call_args_list))
        self.assertFalse(any('让我想一下'==e['answer'] for e in saved.call_args.args[1]['interview_evidence']))
        self.assertEqual(coach.respond.await_count,3)
        coach.close.assert_awaited_once()


if __name__=="__main__":unittest.main()
