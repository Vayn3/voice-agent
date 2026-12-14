import asyncio
import copy
import json
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from backend.app import main
from backend.app.models import SystemConfigIn
from backend.app.services.assessment import explicitly_unknown, finalize_assessment, validate_analysis
from backend.app.services.compiler_migration import migrate_analysis
from backend.app.services.prompt_templates import build_report_analysis_prompt, build_voice_prompt
from backend.app.services.realtime_dialog import build_realtime_system_prompt
from backend.app.services.interview import PlannedInterview, selected_option

ROOT = Path(__file__).resolve().parents[1]
CATALOG = json.loads((ROOT / 'data/courses/compiler-2026.json').read_text())
SPEC = CATALOG['assignment_spec']


def submission(completed=3, score=60):
    return dict(report_brief={}, teacher_attention=[],
        stage_assessments=[dict(stage_id=s['id'], stage_name=s['name'], conclusion='测试证据', tasks=[
            dict(task_id=t['id'], status='partial' if i < completed else 'missing', score=score if i < completed else 0,
                 implementation_details='实际代码逻辑', evidence=['compiler.py:L10'] if i < completed else [],
                 strengths=[], weaknesses=[], verification_questions=['请解释自己的实现？']) for t in s['tasks']])
            for i,s in enumerate(SPEC['stages'])],
        question_plan=[dict(id='q_'+s['id'], stage_id=s['id'], category='implementation', focus='代码与测试',
            question='这个函数如何实现？还可以怎样优化？', follow_up_when_insufficient=['追问一？','追问二？']) for s in SPEC['stages']])


def defense(analysis, theory=80, familiarity=80, reflection=80, answer='结合函数和测试说明了自己的实现'):
    from backend.app.services.classroom_bank import with_classroom_question
    analysis.update(with_classroom_question(analysis))
    plan=analysis['question_plan']
    records=[dict(id=f'r{i}', question=q['question'], answer=answer) for i,q in enumerate(plan)]
    reflection_record=dict(id='r_reflection',question=plan[-1]['reflection_follow_up'],answer=answer)
    events=[dict(record_id=r['id'],question_id=q['id'],category=q['category'],kind='main',assistance='none',answer=answer)
            for q,r in zip(plan,records)]
    events.append(dict(record_id=reflection_record['id'],question_id=plan[-1]['id'],category='ai_experience',kind='dialogue',assistance='none',answer=answer))
    analysis['interview_evidence']=events
    component=lambda score: dict(score=score, rationale='具体证据', evidence=[records[0]['id']])
    data=dict(summary='测试评价', strengths=[], weaknesses=[], improvements=[], familiarity='基本熟悉', familiarity_rationale='依据回答',
        assignment=component(100), oral_defense=component(100),
        reflection=dict(score=reflection, rationale='实际反思回答', evidence=[reflection_record['id']]),
        theory=dict(score=theory,rationale='理论回答',evidence=[next(r['id'] for q,r in zip(plan,records) if q['category']=='theory')]),
        code_familiarity=dict(score=familiarity,rationale='流程测试回答',evidence=[next(r['id'] for q,r in zip(plan,records) if q['category']=='implementation')]),
        question_coverage=[dict(question_id=q['id'], answered=True, record_ids=[r['id']]) for q,r in zip(plan,records)])
    data['question_coverage'][-1]['record_ids'].append(reflection_record['id'])
    records.append(reflection_record)
    return data,records


def version_six_analysis(completed=4):
    from backend.app.services.report_interview import plan_fingerprint,context_for,_candidate
    from backend.app.services.assessment import Question,render_choice
    from backend.app.services.compiler_questions import ai_question,main_question
    result=validate_analysis(submission(completed),SPEC,'all')
    result['interview_policy']=dict(result['interview_policy'],plan_version=6)
    old=[]
    for stage in result['stage_assessments'][:completed]:
        task=stage['tasks'][0]
        for index,focus in enumerate(['strength','design','gap','improvement','theory']):
            q=Question(id=f"report_{stage['stage_id']}_{index+1}",stage_id=stage['stage_id'],stage_name=stage['stage_name'],
                category='theory' if focus=='theory' else 'implementation',
                **_candidate(context_for(result,task,focus),focus,choice=index%2==0,seed=index)).model_dump()
            q['follow_up_when_insufficient']=[render_choice(c) for c in q['guidance_choices']]
            old.append(q)
    if completed:
        stage=result['stage_assessments'][completed-1]
        old.append(Question(id='ai_reflection',stage_id=stage['stage_id'],stage_name=stage['stage_name'],
            focus='AI使用与反思',interview_focus='ai_reflection',**main_question(ai_question(),choice=False)).model_dump())
    result['question_plan']=old
    result['_interview_plan_generation']=dict(version=6,status='model',source_fingerprint=plan_fingerprint(old),
        manual_curated_ids=[q['id'] for q in old])
    return result


class CompilerProgressTests(unittest.TestCase):
    def test_four_phases_and_stage_three_four_anchors(self):
        self.assertEqual([s['id'] for s in SPEC['stages']], ['phase1','phase2','phase3','phase4'])
        for completed,anchor in [(1,70),(2,80),(3,90),(4,95)]:
            with self.subTest(completed=completed):
                result=validate_analysis(submission(completed),SPEC,'all')
                self.assertEqual(result['stage_progress']['stage_index'],completed)
                self.assertEqual(result['preliminary_assignment_score'],anchor)

    def test_optional_features_and_later_zeroes_do_not_dilute_progress(self):
        data=submission(3)
        for s in data['stage_assessments']:
            for t in s['tasks']:
                if t['task_id'] in {'p1-extensions','p3-optimization','p2-error-coverage'}:
                    t.update(status='missing',score=0,evidence=[])
        self.assertEqual(validate_analysis(data,SPEC,'all')['preliminary_assignment_score'],90)

    def test_orphan_target_code_cannot_skip_missing_prerequisites(self):
        data=submission(0)
        data['stage_assessments'][3]=submission(4)['stage_assessments'][3]
        result=validate_analysis(data,SPEC,'all')
        self.assertEqual(result['stage_progress']['stage_index'],0)

    def test_claimed_implementation_requires_source_evidence(self):
        data=submission(3); data['stage_assessments'][0]['tasks'][0]['evidence']=[]
        with self.assertRaises(ValueError):validate_analysis(data,SPEC,'all')

    def test_single_submission_always_evaluates_all_four_phases(self):
        self.assertEqual(len(validate_analysis(submission(3),SPEC,'phase1')['stage_assessments']),4)

    def test_later_report_claims_and_orphan_target_do_not_expand_two_completed_stages(self):
        data=submission(2)
        data['stage_assessments'][2]['tasks'][0].update(status='insufficient_evidence',score=0,
            implementation_details='报告描述计划实现中间代码，尚无源码验证。',evidence=['report.md:阶段三'])
        data['stage_assessments'][3]=submission(4)['stage_assessments'][3]
        result=validate_analysis(data,SPEC,'all')
        self.assertEqual(result['stage_progress']['stage_index'],2)
        self.assertEqual(len(result['question_plan']),2)
        self.assertEqual({q['stage_id'] for q in result['question_plan']},{'phase1','phase2'})

    def test_version_seven_cache_simplifies_without_reanalyzing_files(self):
        from backend.app.services.report_interview import refine_report_plan
        old=version_six_analysis()
        old['question_plan']=[q for q in old['question_plan'] if q['interview_focus']!='strength']
        old['interview_policy']['plan_version']=7
        with patch('openai.OpenAI',side_effect=AssertionError('不得调用模型')):
            new=migrate_analysis(old,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='旧规则')
            self.assertIs(refine_report_plan(new,SystemConfigIn(dashscope_api_key='test-only')),new)
        self.assertEqual(len(old['question_plan']),17)
        self.assertEqual(len(new['question_plan']),4)
        self.assertEqual(new['_interview_plan_generation']['source_plan_version'],7)
        self.assertNotIn('ai_reflection',{q['id'] for q in new['question_plan']})

    def test_partial_lexer_does_not_trigger_questions_about_unimplemented_parser(self):
        data=submission(0)
        task=data['stage_assessments'][0]['tasks'][0]
        task.update(status='partial',score=80,evidence=['lex.l:L1'],verification_questions=['你的记号是如何输出的？'])
        data['question_plan'][0].update(task_id='p1-lexer',question='解释语法树如何连接？')
        result=validate_analysis(data,SPEC,'all')
        self.assertIn('名字和数字',result['question_plan'][0]['question'])
        self.assertTrue(all(q['task_id'] in {'p1-lexer',''} for q in result['question_plan']))
        self.assertNotIn('语法树',''.join(q['question'] for q in result['question_plan']))

    def test_future_parser_interface_questions_are_not_used_as_lexer_fallback(self):
        data=submission(0)
        data['stage_assessments'][0]['tasks'][0].update(status='partial',score=80,evidence=['lex.l:L1'],
            verification_questions=['当前printf输出格式如何转换为Yacc/Bison的Token类型和yylval？'])
        result=validate_analysis(data,SPEC,'all')
        self.assertIn('名字和数字',result['question_plan'][0]['question'])
        self.assertNotIn('yylval',''.join(q['question'] for q in result['question_plan']))

    def test_completed_stage_counts_are_one_each_with_embedded_reflection(self):
        for complete in [1,2,3,4]:
            result=validate_analysis(submission(complete),SPEC,'all');plan=result['question_plan']
            self.assertEqual(len(plan),complete)
            for stage in SPEC['stages'][:complete]:
                count=sum(q['stage_id']==stage['id'] and q['category']!='ai_experience' for q in plan)
                self.assertEqual(count,1)
            self.assertEqual(sum(q['category']=='ai_experience' for q in plan),0)
            self.assertTrue(plan[-1]['reflection_follow_up'])
            self.assertEqual(sum(bool(q.get('reflection_follow_up')) for q in plan),1)
            from backend.app.services.assessment import compiler_coverage_threshold
            coverage=compiler_coverage_threshold(plan,SPEC)
            self.assertEqual(coverage['main_questions_per_stage_max'],1)
            self.assertEqual(coverage['classroom_questions'],1)
            self.assertEqual(coverage['global_reflection_questions'],0)
            self.assertNotIn('theory',{q['category'] for q in plan})
            self.assertTrue(all(2<=len(q['guidance_choices'])<=3 for q in plan))
            self.assertTrue(all(len(cue['options'])==2 for q in plan for cue in q['guidance_choices']))
            self.assertTrue(all('函数' not in q['question'] and '行号' not in q['question'] for q in plan))
            if complete==3:self.assertNotIn('phase4',{q['stage_id'] for q in plan})
        self.assertEqual(len(validate_analysis(submission(0),SPEC,'all')['question_plan']),1)

    def test_main_types_alternate_and_are_balanced_for_full_or_single_task_scope(self):
        cases=[submission(i) for i in [1,2,3,4]]
        for task_id in [t['id'] for s in SPEC['stages'] for t in s['tasks'] if not t['optional']]:
            data=submission(0)
            next(t for s in data['stage_assessments'] for t in s['tasks'] if t['task_id']==task_id).update(
                status='partial',score=70,evidence=['report.docx:功能说明'])
            cases.append(data)
        for data in cases:
            plan=validate_analysis(data,SPEC,'all')['question_plan']
            choices=[q for q in plan if q['question_type']=='choice']
            self.assertLessEqual(abs(len(choices)-(len(plan)-len(choices))),2)
            for sid in {q['stage_id'] for q in plan}:
                stage=[q for q in plan if q['stage_id']==sid]
                if not stage[0].get('stage_id'):continue
                self.assertEqual(len(stage),1)
                self.assertNotIn('你怎样理解当前',''.join(q['question'] for q in stage))
            for q in choices:
                self.assertGreaterEqual(len(q['options']),2)
                if q.get('choice_evaluation')=='reasoning':self.assertIsNone(q['correct_option'])
                else:self.assertLess(ord(q['correct_option'])-65,len(q['options']))

    def test_partial_interview_marks_unasked_reflection_without_fabricating_evidence(self):
        analysis=validate_analysis(submission(1),SPEC,'all');data,records=defense(analysis)
        index=next(i for i,q in enumerate(analysis['question_plan']) if q['category']=='theory')
        records=records[index:index+1];rid=records[0]['id']
        analysis['interview_evidence']=[dict(record_id=rid,question_id=analysis['question_plan'][index]['id'],
                                            category='theory',kind='main',answer=records[0]['answer'])]
        for i,item in enumerate(data['question_coverage']):
            item.update(answered=i==index,record_ids=[rid] if i==index else [])
        for reflection in [dict(score=0,rationale='还没问到',evidence=[]),
                           dict(score=40,rationale='根据技术题表现推测反思能力',evidence=[rid])]:
            data['reflection']=reflection
            grade=finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)
            self.assertIsNone(grade['final_score'])
            self.assertEqual(grade['reflection']['assessment_status'],'not_assessed')
            self.assertIsNone(grade['reflection']['score'])
            self.assertEqual(grade['reflection']['evidence'],[])
            self.assertEqual(grade['reflection']['adjustment'],0)
            self.assertIsNone(grade['code_familiarity']['score'])
            self.assertEqual(grade['code_familiarity']['assessment_status'],'not_assessed')

    def test_reflection_cannot_borrow_technical_record_when_actually_asked(self):
        analysis=validate_analysis(submission(1),SPEC,'all');data,records=defense(analysis)
        data['reflection']['evidence']=[records[0]['id']]
        with self.assertRaisesRegex(ValueError,'reflection必须引用本维度'):
            finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)

    def test_choice_recognition_is_capped_without_inflating_independent_mastery(self):
        analysis=validate_analysis(submission(1),SPEC,'all');data,records=defense(analysis,100,100,100)
        events=[]
        for event,r in zip(analysis['interview_evidence'],records):
            r['answer']='我选第一项'
            events.append(dict(record_id=r['id'],question_id=event['question_id'],category=event['category'],kind='main',
                question_type='choice',options=['先识别记号再交给后续环节处理','直接执行并输出最终结果'],
                answer=r['answer'],choice_correct=True,understanding='clear',understanding_source='model'))
        analysis['interview_evidence']=events
        grade=finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)
        for key in ['theory','code_familiarity','reflection']: self.assertEqual(grade[key]['score'],65)
        self.assertEqual(grade['assistance_summary']['independent_main_answers'],0)

    def test_normal_understanding_preserves_90_and_95_baselines(self):
        for stage,expected in [(3,90),(4,95)]:
            analysis=validate_analysis(submission(stage),SPEC,'all');data,records=defense(analysis)
            grade=finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)
            self.assertEqual(grade['final_score'],expected)
            self.assertEqual(grade['assignment']['score'],expected) # Ignore model's invented 100.

    def test_strong_oral_performance_respects_stage_ceiling(self):
        analysis=validate_analysis(submission(3),SPEC,'all');data,records=defense(analysis,100,100,100)
        self.assertEqual(finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)['final_score'],94)

    def test_inability_to_explain_own_code_caps_grade(self):
        analysis=validate_analysis(submission(4),SPEC,'all');data,records=defense(analysis,100,20,100)
        self.assertLessEqual(finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)['final_score'],69)

    def test_explicit_unknown_counts_as_answer_but_not_mastery(self):
        analysis=validate_analysis(submission(3),SPEC,'all');data,records=defense(analysis,100,100,100,answer='这个我不太会')
        grade=finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)
        self.assertEqual(grade['missing_required_questions'],[])
        self.assertEqual(grade['status'],'final')
        self.assertLessEqual(grade['theory']['score'],20)
        self.assertLessEqual(grade['code_familiarity']['score'],20)
        self.assertLessEqual(grade['final_score'],69)
        self.assertFalse(explicitly_unknown('这里不会溢出，因为使用了长度检查'))
        self.assertTrue(explicitly_unknown('你帮我选一个'))
        self.assertTrue(explicitly_unknown('给我个提示吧'))

    def test_fabricated_defense_evidence_must_be_repaired(self):
        analysis=validate_analysis(submission(3),SPEC,'all');data,records=defense(analysis)
        data['theory']['evidence']=['invented-record']
        with self.assertRaises(ValueError):finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)

    def test_guided_choice_only_answers_do_not_become_independent_mastery(self):
        for correct,explanation,cap in [(True,False,65),(False,False,20),(True,True,80)]:
            with self.subTest(correct=correct,explanation=explanation):
                analysis=validate_analysis(submission(2),SPEC,'all')
                data,records=defense(analysis,100,100,100,answer='我不知道')
                events=[]
                for index,event in enumerate(list(analysis['interview_evidence'])):
                    q=next(q for q in analysis['question_plan'] if q['id']==event['question_id'])
                    main_record=next(r for r in records if r['id']==event['record_id'])
                    hint=dict(id=f'h{index}',question=q['follow_up_when_insufficient'][0],
                              answer='我选择这一项，因为需要先看输入的内容再核对处理结果' if explanation else 'A')
                    records.append(hint)
                    next(c for c in data['question_coverage'] if c['question_id']==q['id'])['record_ids'].append(hint['id'])
                    events.extend([dict(record_id=main_record['id'],question_id=q['id'],category=event['category'],
                        kind='main',guidance_level=0,answer=main_record['answer']),
                        dict(record_id=hint['id'],question_id=q['id'],category=event['category'],kind='hint',
                             guidance_level=1,choice_correct=correct,answer=hint['answer'])])
                analysis['interview_evidence']=events
                grade=finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)
                for component in ['theory','code_familiarity','reflection']:
                    self.assertEqual(grade[component]['score'],cap)
                self.assertEqual(grade['assistance_summary']['independent_main_answers'],0)

    def test_hint_answer_cannot_cover_a_different_main_question(self):
        analysis=validate_analysis(submission(1),SPEC,'all');data,records=defense(analysis)
        analysis['interview_evidence']=[dict(record_id=records[0]['id'],question_id=analysis['question_plan'][1]['id'])]
        with self.assertRaisesRegex(ValueError,'对应主问题'):
            finalize_assessment(data,analysis['question_plan'],records,'当前项目',analysis=analysis)

    def test_new_interview_policy_keeps_old_grade_and_does_not_repeat_migration(self):
        old=validate_analysis(submission(2),SPEC,'all')
        old['interview_policy']={'plan_version':2,'control_mode':'planned_tts'}
        old['final_assessment']={'final_score':45,'status':'final'}
        updated=migrate_analysis(old,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='旧规则')
        self.assertEqual(updated['final_assessment']['final_score'],45)
        self.assertEqual(len(updated['question_plan']),2)
        self.assertEqual(updated['coverage_threshold']['max_main_questions'],2)
        self.assertTrue(updated['interview_policy_updated'])
        self.assertEqual(updated['previous_interviews'][0]['final_assessment']['final_score'],45)
        self.assertIs(migrate_analysis(updated,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='新规则'),updated)

    def test_simpler_questions_keep_verified_evidence_grade_and_cached_plan(self):
        from backend.app.services.report_interview import refine_report_plan
        old=version_six_analysis()
        design=next(q for q in old['question_plan'] if q['interview_focus']=='design')
        design['question']='你为什么决定先把整数这一条编译链路做完整？'
        design['report_context']['report_summary']='人工核实：任务书允许明确说明整型范围限制。'
        old['file_reviews']=[dict(file='original.c',findings=[dict(evidence=['完整原始证据'])])]
        old['final_assessment']={'final_score':95,'status':'final'}
        old['interview_evidence']=[dict(question_id=old['question_plan'][0]['id'],record_id='existing-answer')]
        before=copy.deepcopy(old)
        with patch('openai.OpenAI',side_effect=AssertionError('不得重新调用模型')):
            updated=migrate_analysis(old,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='旧规则')
            self.assertIs(refine_report_plan(updated,SystemConfigIn(dashscope_api_key='test-only')),updated)
        self.assertEqual(old,before)
        self.assertEqual(len(updated['question_plan']),4)
        for key in ['file_reviews','stage_assessments','stage_progress','final_assessment','interview_evidence']:
            self.assertEqual(updated[key],old[key])
        from backend.app.services.method_questions import CODE_DETAIL
        retained={q['id']:q for q in updated['question_plan']}
        for q in retained.values():
            self.assertLessEqual(len(q['question']),65)
            self.assertFalse(CODE_DETAIL.search(q['question']))
            self.assertTrue(q['learning_goal'])
        self.assertEqual(retained[design['id']]['report_context']['report_summary'],design['report_context']['report_summary'])
        self.assertNotEqual(retained[design['id']]['question'],design['question'])
        self.assertEqual(updated['previous_interviews'][0]['question_plan'],old['question_plan'])
        self.assertEqual(updated['_interview_plan_generation']['version'],11)
        self.assertEqual(updated['_interview_plan_generation']['previous_manual_curated_ids'],old['_interview_plan_generation']['manual_curated_ids'])
        self.assertEqual(len(updated['_interview_plan_generation']['removed_question_ids']),17)
        self.assertIs(migrate_analysis(updated,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='新规则'),updated)

    def test_malformed_old_topics_rebuild_from_saved_evidence(self):
        old=version_six_analysis(2)
        old['question_plan'][0]['interview_focus']='design'
        with patch('openai.OpenAI',side_effect=AssertionError('不得重新调用模型')):
            updated=migrate_analysis(old,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='旧规则')
        self.assertEqual(len(updated['question_plan']),2)
        self.assertEqual(updated['stage_assessments'],old['stage_assessments'])
        self.assertEqual({q['stage_id'] for q in updated['question_plan']},{'phase1','phase2'})

    def test_prompts_exclude_infinite_remediation_and_seven_stage_policy(self):
        analysis=validate_analysis(submission(3),SPEC,'all')
        prompt=build_realtime_system_prompt(build_voice_prompt(analysis),analysis['question_plan'])
        self.assertIn('1个作业主问题',prompt)
        self.assertIn('最多2轮延伸',prompt)
        self.assertIn('不计入主问题',prompt)
        self.assertNotIn('最多10问',prompt)
        self.assertIn('顺着实际回答回应疑问',prompt)
        self.assertNotIn('最多追问两次',prompt)
        self.assertNotIn('四类反思问题',prompt)
        review=build_report_analysis_prompt(student_name='测试',course_name='编译',assignment_name='编译器',assignment_spec=SPEC)
        self.assertIn('不得为材料未提到或明确未实现的阶段生成必答题',review)

    def test_historical_grades_and_evidence_are_preserved_and_migration_is_idempotent(self):
        legacy_spec=json.loads((ROOT/'tests/fixtures/compiler-v1.json').read_text())
        old=dict(report_brief={},stage_assessments=[dict(stage_id=s['id'],stage_name=s['name'],conclusion='旧审查',tasks=[
            dict(task_id=t['id'],status='partial',score=80,implementation_details='旧源码证据',evidence=['a.c:L10'],
                strengths=[],weaknesses=[],verification_questions=[]) for t in s['tasks']]) for s in legacy_spec['stages']],
            question_plan=[],final_assessment={'final_score':93},file_reviews=[{'evidence':'原始审查全文'}])
        before=copy.deepcopy(old)
        upgraded=migrate_analysis(old,SPEC,course_name='编译',previous_spec=legacy_spec,previous_stage='all',previous_requirements='旧要求')
        self.assertEqual(old,before)
        self.assertEqual(upgraded['legacy_evaluation']['result']['final_assessment']['final_score'],93)
        self.assertNotIn('final_assessment',upgraded)
        self.assertEqual(len(upgraded['stage_assessments']),4)
        self.assertEqual(upgraded['file_reviews'],old['file_reviews'])
        self.assertIs(migrate_analysis(upgraded,SPEC,course_name='编译',previous_spec=SPEC,previous_stage='all',previous_requirements='新要求'),upgraded)


class InterviewLimitTests(unittest.IsolatedAsyncioTestCase):
    def test_progress_has_no_extra_main_after_one_each(self):
        plan=validate_analysis(submission(4),SPEC,'all')['question_plan']
        interview=PlannedInterview(plan)
        interview.index=0
        interview._issue_main()
        self.assertEqual(interview.progress()['stage_main_questions'],1)
        interview.index=3
        interview._issue_main()
        self.assertEqual(interview.progress()['stage_main_questions'],1)
        self.assertEqual(interview.progress()['stage_main_questions_asked'],1)
        self.assertEqual(interview.progress()['total_main_questions'],4)

    def test_unknown_uses_two_or_three_choices_and_main_count_never_truncates_at_ten(self):
        plan=validate_analysis(submission(4),SPEC,'all')['question_plan']
        interview=PlannedInterview(plan)
        issued=[interview.start()]
        while True:
            question=interview.answer('这个我不太了解')
            if question is None:break
            issued.append(question)
        self.assertEqual(interview.main_questions_asked,4)
        self.assertEqual(interview.follow_up_questions_asked,sum(len(q['guidance_choices']) for q in plan))
        self.assertEqual(interview.questions_asked,len(issued))
        self.assertEqual(sum(e['kind']=='main' for e in interview.answer_events),4)
        self.assertEqual(interview.progress()['total_main_questions'],4)
        self.assertLessEqual(max(e['guidance_level'] for e in interview.answer_events),3)
        hints=[text for text in issued if '选择题提示' in text]
        self.assertTrue(all('A，' in text and 'B，' in text for text in hints))

    def test_correct_choice_is_recorded_as_guided_and_does_not_spend_main_budget(self):
        plan=validate_analysis(submission(2),SPEC,'all')['question_plan']
        interview=PlannedInterview(plan);interview.start()
        interview.answer('这啥意思')
        self.assertEqual(interview.main_questions_asked,1)
        interview.answer(plan[0]['guidance_choices'][0]['correct_option'])
        self.assertEqual(interview.main_questions_asked,1)
        interview.answer(plan[0]['guidance_choices'][1]['correct_option'])
        self.assertEqual(interview.main_questions_asked,2)
        self.assertTrue(interview.answer_events[1]['choice_correct'])
        self.assertEqual(interview.answer_events[1]['guidance_level'],1)
        self.assertEqual(selected_option('我选第二个',['甲','乙']),'B')
        self.assertEqual(selected_option('第一个',['甲','乙']),'A')
        self.assertIsNone(selected_option('第一个还是第二个',['甲','乙']))

    def test_independent_explanation_advances_without_unnecessary_choices(self):
        plan=validate_analysis(submission(2),SPEC,'all')['question_plan']
        interview=PlannedInterview(plan);interview.start()
        interview.answer('词法分析先把输入字符组成记号，再交给后面的处理环节')
        self.assertEqual(interview.main_questions_asked,2)
        self.assertEqual(interview.follow_up_questions_asked,0)

    async def test_controlled_dialogue_filters_freeform_audio_and_finishes_after_one_followup(self):
        async def blocked():await asyncio.Event().wait()
        def event(code,payload):return dict(message_type='SERVER_FULL_RESPONSE',event=code,payload_msg=payload)
        def audio(value):return dict(message_type='SERVER_ACK',payload_msg=value)
        responses=[event(350,dict(tts_type='default',reply_id='free')),audio(b'nope'),
            event(350,dict(tts_type='chat_tts_text',reply_id='main')),audio(b'main'),event(359,dict(reply_id='main')),
            event(451,dict(results=[dict(text='我不知道')])),event(459,{}),
            event(350,dict(tts_type='default',reply_id='free2')),audio(b'nope'),
            event(350,dict(tts_type='chat_tts_text',reply_id='follow')),audio(b'next'),event(359,dict(reply_id='follow')),
            event(451,dict(results=[dict(text='我不知道')])),event(459,{}),
            event(350,dict(tts_type='chat_tts_text',reply_id='end')),audio(b'done'),event(359,dict(reply_id='end'))]
        client=SimpleNamespace(connect=AsyncMock(),say_hello=AsyncMock(),speak_text=AsyncMock(),send_audio=AsyncMock(),
            receive=AsyncMock(side_effect=responses),finish_session=AsyncMock(),finish_connection=AsyncMock(),close=AsyncMock())
        ws=SimpleNamespace(accept=AsyncMock(),send_json=AsyncMock(),send_bytes=AsyncMock(),close=AsyncMock(),receive=AsyncMock(side_effect=blocked))
        plan=[dict(id='only',question='解释自己的函数？',follow_up_when_insufficient=['指出一处自己检查过的代码？'])]
        session=SimpleNamespace(status='completed',result={'voice_qa_prompt':'测试','question_plan':plan,'grading_policy':{'version':2}},student_user_id=None)
        with patch.object(main.store,'get',return_value=session),patch.object(main.store,'add_qa_record') as saved,\
             patch.object(main.store,'update_result'),patch.object(main.config_store,'read_private',return_value=SystemConfigIn()),\
             patch.object(main,'RealtimeDialogClient',return_value=client):
            await asyncio.wait_for(main.voice_qa_websocket(ws,'planned-test'),1)
        self.assertEqual(saved.call_count,2)
        self.assertEqual(client.speak_text.await_count,2) # One follow-up, then closing phrase.
        self.assertEqual([c.args[0] for c in ws.send_bytes.call_args_list],[b'main',b'next',b'done'])
        self.assertTrue(any(c.args[0].get('ended') for c in ws.send_json.call_args_list))

    async def test_three_choice_hints_are_saved_separately_from_the_single_main(self):
        async def blocked():await asyncio.Event().wait()
        def event(code,payload):return dict(message_type='SERVER_FULL_RESPONSE',event=code,payload_msg=payload)
        responses=[]
        for index in range(4):
            responses.extend([event(350,dict(tts_type='chat_tts_text',reply_id=f'r{index}')),
                event(359,dict(reply_id=f'r{index}')),event(451,dict(results=[dict(text='我不知道')])),event(459,{})])
        responses.extend([event(350,dict(tts_type='chat_tts_text',reply_id='end')),event(359,dict(reply_id='end'))])
        client=SimpleNamespace(connect=AsyncMock(),say_hello=AsyncMock(),speak_text=AsyncMock(),send_audio=AsyncMock(),
            receive=AsyncMock(side_effect=responses),finish_session=AsyncMock(),finish_connection=AsyncMock(),close=AsyncMock())
        ws=SimpleNamespace(accept=AsyncMock(),send_json=AsyncMock(),send_bytes=AsyncMock(),close=AsyncMock(),receive=AsyncMock(side_effect=blocked))
        plan=[validate_analysis(submission(1),SPEC,'all')['question_plan'][-1]]
        plan[0]['guidance_choices']=(plan[0]['guidance_choices']*3)[:3]
        session=SimpleNamespace(status='completed',student_user_id=None,result=dict(question_plan=plan,
            grading_policy={'version':2},interview_policy={'plan_version':3}))
        ids=iter(['main','hint1','hint2','hint3'])
        with patch.object(main.store,'get',return_value=session),patch.object(main.store,'add_qa_record',side_effect=lambda **kw:SimpleNamespace(id=next(ids))) as saved,\
             patch.object(main.store,'update_result') as updated,patch.object(main.config_store,'read_private',return_value=SystemConfigIn()),\
             patch.object(main,'RealtimeDialogClient',return_value=client):
            await asyncio.wait_for(main.voice_qa_websocket(ws,'guided-test'),1)
        self.assertEqual(saved.call_count,4)
        result=updated.call_args.args[1]
        self.assertEqual(result['voice_interview']['main_questions_asked'],1)
        self.assertEqual(result['voice_interview']['follow_up_questions_asked'],3)
        self.assertEqual([event['guidance_level'] for event in result['interview_evidence']],[0,1,2,3])
        self.assertEqual(result['voice_interview']['record_ids'],['main','hint1','hint2','hint3'])
        self.assertEqual(client.speak_text.await_count,4)

    async def test_tenth_answer_is_saved_before_automatic_eleventh_question(self):
        async def blocked():await asyncio.Event().wait()
        responses=[]
        for i in range(10):
            responses.extend([dict(message_type='SERVER_FULL_RESPONSE',event=359,payload_msg={'text':f'问题{i+1}？'}),
                              dict(message_type='SERVER_FULL_RESPONSE',event=459,payload_msg={'text':f'回答{i+1}'})])
        client=SimpleNamespace(connect=AsyncMock(),chat_text_query=AsyncMock(),send_audio=AsyncMock(),
            receive=AsyncMock(side_effect=responses),finish_session=AsyncMock(),finish_connection=AsyncMock(),close=AsyncMock())
        websocket=SimpleNamespace(accept=AsyncMock(),send_json=AsyncMock(),send_bytes=AsyncMock(),close=AsyncMock(),receive=AsyncMock(side_effect=blocked))
        session=SimpleNamespace(status='completed',result={'voice_qa_prompt':'测试','question_plan':[],'grading_policy':{'version':2}},student_user_id=None)
        with patch.object(main.store,'get',return_value=session),patch.object(main.store,'add_qa_record') as saved,\
             patch.object(main.store,'update_result') as updated,patch.object(main.config_store,'read_private',return_value=SystemConfigIn()),\
             patch.object(main,'RealtimeDialogClient',return_value=client):
            await asyncio.wait_for(main.voice_qa_websocket(websocket,'limit-test'),1)
        self.assertEqual(client.receive.await_count,20)
        self.assertEqual(saved.call_count,10)
        self.assertEqual(saved.call_args.kwargs['answer'],'回答10')
        done=[c.args[0] for c in websocket.send_json.call_args_list if c.args[0]['type']=='done'][0]
        self.assertEqual(done['reason'],'question_limit')
        self.assertTrue(updated.call_args.args[1]['voice_interview']['limit_reached'])
