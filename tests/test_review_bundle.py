import copy
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
from unittest.mock import patch
import unittest

from backend.app.models import SystemConfigIn
from backend.app.services.dashscope_analyzer import analyze_report_file
from backend.app.services.review_bundle import ReviewCache, consolidate_reviews


class ReviewBundleTests(unittest.TestCase):
    def test_large_reviews_are_merged_with_coverage_and_full_originals_unchanged(self):
        reviews=[dict(file=f'source{i}.c',chunk=1,findings=[dict(task_id='p1-lexer',implementation_details='重复说明'*1000,
            evidence=[f'source{i}.c:L1'])]) for i in range(6)]
        before=copy.deepcopy(reviews);calls=[]
        def complete(client,model,messages,validate,**kwargs):
            batch=json.loads(messages[-1]['content'].split('本批全部审查：')[1]);calls.append(batch)
            return validate(dict(covered_review_ids=[r['review_id'] for r in batch],findings=[dict(
                task_id='p1-lexer',implementation_details='合并词法规则与限制',evidence=[r['file']+':L1' for r in batch],
                source_review_ids=[r['review_id'] for r in batch])]))
        with tempfile.TemporaryDirectory() as folder:
            kwargs=dict(limit=3000,client=None,model='test',complete=complete,cache=ReviewCache(Path(folder)),workers=4)
            result,meta=consolidate_reviews(reviews,**kwargs)
            count=len(calls)
            result2,meta2=consolidate_reviews(reviews,**kwargs)
        self.assertGreater(meta['original_characters'],3000)
        self.assertLessEqual(meta['synthesis_characters'],3000)
        self.assertEqual(reviews,before)
        self.assertEqual(result,result2)
        self.assertEqual(len(calls),count)
        self.assertEqual({r['review_id'] for batch in calls for r in batch},{f'r{i:04d}' for i in range(6)})

    def test_missing_review_or_task_in_consolidation_is_rejected(self):
        reviews=[dict(file='a.c',findings=[dict(task_id='actual-task',implementation_details='x'*4000,evidence=['a.c:L1'])])]
        for missing in ['review','task','source']:
            def complete(client,model,messages,validate,**kwargs):
                return validate(dict(covered_review_ids=[] if missing=='review' else ['r0000'],findings=[dict(
                    task_id='other' if missing=='task' else 'actual-task',implementation_details='事实',evidence=['a.c:L1'],
                    source_review_ids=[] if missing=='source' else ['r0000'])]))
            with self.subTest(missing=missing),self.assertRaises(ValueError):
                consolidate_reviews(reviews,limit=3000,client=None,model='test',complete=complete,cache=ReviewCache(None),workers=1)

    def test_third_consolidation_level_is_accepted_when_it_reaches_budget(self):
        lengths=iter([5000,3000,1000])
        def complete(client,model,messages,validate,**kwargs):
            return validate(dict(covered_review_ids=['r0000'],findings=[dict(task_id='task',
                implementation_details='x'*next(lengths),evidence=['a.c:L1'],source_review_ids=['r0000'])]))
        reviews=[dict(file='a.c',findings=[dict(task_id='task',implementation_details='x'*8000,evidence=['a.c:L1'])])]
        result,meta=consolidate_reviews(reviews,limit=2000,client=None,model='test',complete=complete,cache=ReviewCache(None),workers=1)
        self.assertEqual(meta['levels'],3)
        self.assertLessEqual(meta['synthesis_characters'],2000)

    def test_missing_line_reference_uses_actual_file_provenance_without_inventing_a_line(self):
        def complete(client,model,messages,validate,**kwargs):
            return validate(dict(covered_review_ids=['r0000'],findings=[dict(task_id='optional-feature',
                implementation_details='该文件未涉及选做扩展，需联合其他文件判断',evidence=[],source_review_ids=['r0000'])]))
        reviews=[dict(file='actual/lex.l',chunk=2,findings=[dict(task_id='optional-feature',implementation_details='x'*5000,evidence=[])])]
        result,meta=consolidate_reviews(reviews,limit=2000,client=None,model='test',complete=complete,cache=ReviewCache(None),workers=1)
        citation=result[0]['findings'][0]['evidence'][0]
        self.assertIn('actual/lex.l',citation)
        self.assertIn('第2块',citation)
        self.assertIn('未定位具体行号',citation)
        self.assertNotIn(':L',citation)

    def test_partial_cached_consolidation_carries_remaining_originals_without_more_model_calls(self):
        reviews=[dict(file=f'unit{i}.c',findings=[dict(task_id='task',implementation_details='x'*4000,evidence=[f'unit{i}.c:L1'])])
                 for i in range(6)]
        calls=[]
        def complete(client,model,messages,validate,**kwargs):
            calls.append(messages)
            if len(calls)>=3:raise RuntimeError('third batch unavailable')
            batch=json.loads(messages[-1]['content'].split('本批全部审查：')[1])
            ids=[r['review_id'] for r in batch]
            return validate(dict(covered_review_ids=ids,findings=[dict(task_id='task',implementation_details='保留事实',
                evidence=[r['file']+':L1' for r in batch],source_review_ids=ids)]))
        with tempfile.TemporaryDirectory() as folder:
            kwargs=dict(limit=21000,client=None,model='test',complete=complete,cache=ReviewCache(Path(folder)),workers=1)
            with self.assertRaisesRegex(RuntimeError,'unavailable'):consolidate_reviews(reviews,**kwargs)
            count=len(calls)
            result,meta=consolidate_reviews(reviews,**kwargs)
        self.assertEqual(len(calls),count)
        self.assertGreater(meta['reused_batches'],0)
        originals=[r for group in result for r in group.get('original_reviews',[])]
        self.assertEqual({r['file'] for r in originals},{'unit4.c','unit5.c'})
        self.assertTrue(all(r['findings'][0]['implementation_details']=='x'*4000 for r in originals))

    def test_completed_file_reviews_survive_failed_synthesis_and_changed_source_invalidates_cache(self):
        review_calls=[]
        should_fail=True
        def complete(client,model,messages,validate,**kwargs):
            if '全部文件审查记录：' in messages[-1]['content']:
                if should_fail:raise RuntimeError('synthesis offline')
                return dict(scoring_scope='当前作业',question_plan=[],stage_assessments=[])
            review_calls.append(messages[-1]['content'])
            return validate(dict(findings=[dict(task_id='p1-lexer',implementation_details='真实审查',evidence=['a.c:L1'])]))
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);source=root/'a.c';source.write_text('int main(){}')
            kwargs=dict(file_path=source,student_name='验收',course_name='课程',assignment_name='作业',
                config=SystemConfigIn(),review_cache_dir=root/'cache')
            with patch('backend.app.services.dashscope_analyzer._client',return_value=SimpleNamespace()), \
                 patch('backend.app.services.dashscope_analyzer._json_completion',side_effect=complete):
                with self.assertRaisesRegex(RuntimeError,'synthesis offline'):analyze_report_file(**kwargs)
                should_fail=False
                result=analyze_report_file(**kwargs)
                self.assertEqual(len(review_calls),1)
                source.write_text('int main(){return 1;}')
                analyze_report_file(**kwargs)
                self.assertEqual(len(review_calls),2)
        self.assertEqual(result['file_coverage'][0]['status'],'reviewed')

    def test_analysis_over_old_review_budget_reaches_synthesis_and_keeps_raw_reviews(self):
        raw_detail='完整文件事实'*700
        def complete(client,model,messages,validate,**kwargs):
            prompt=messages[-1]['content']
            if '本批全部审查：' in prompt:
                batch=json.loads(prompt.split('本批全部审查：')[1])
                return validate(dict(covered_review_ids=[r['review_id'] for r in batch],findings=[dict(
                    task_id='p1-lexer',implementation_details='合并具体证据',evidence=[r['file']+':L1' for r in batch],
                    source_review_ids=[r['review_id'] for r in batch])]))
            if '全部文件审查记录：' in prompt:
                self.assertIn('合并具体证据',prompt)
                return dict(scoring_scope='当前作业',question_plan=[],stage_assessments=[])
            name=prompt.split('\n文件：')[1].split('；块')[0]
            return validate(dict(findings=[dict(task_id='p1-lexer',implementation_details=raw_detail,evidence=[name+':L1'])]))
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);manifest=[]
            for i in range(3):
                p=root/f'unit{i}.c';p.write_text(f'int unit{i};')
                manifest.append(dict(name=p.name,stored_path=str(p),kind='source'))
            with patch('backend.app.services.dashscope_analyzer._client',return_value=SimpleNamespace()), \
                 patch('backend.app.services.dashscope_analyzer._json_completion',side_effect=complete), \
                 patch('backend.app.services.dashscope_analyzer.MAX_REVIEW_CHARS',3000):
                result=analyze_report_file(file_path=root,student_name='验收',course_name='课程',assignment_name='作业',
                    config=SystemConfigIn(),submission_files=manifest)
        self.assertEqual(len(result['file_reviews']),3)
        self.assertTrue(all(r['findings'][0]['implementation_details']==raw_detail for r in result['file_reviews']))
        self.assertEqual(len(result['file_coverage']),3)
        self.assertGreater(result['_meta']['review_consolidation']['levels'],0)
        self.assertIn('review_summaries',result)


if __name__=='__main__':unittest.main()
