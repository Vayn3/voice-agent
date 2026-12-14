"""Persist completed reviews and bound the input to cross-file synthesis."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
from pathlib import Path
from uuid import uuid4

from backend.app.services.prompt_context import compact_json
from backend.app.services.prompt_templates import TRUST_BOUNDARY

BATCH_REVIEW_CHARS = 48_000


class ReviewCache:
    def __init__(self, directory: Path | None):
        self.directory = directory
        if directory:
            directory.mkdir(parents=True, exist_ok=True)

    def key(self, value) -> str:
        return hashlib.sha256(compact_json(value).encode('utf-8')).hexdigest()

    def read(self, key: str):
        if self.directory:
            try:
                value = json.loads((self.directory / f'{key}.json').read_text())
                return value if isinstance(value, dict) else None
            except (OSError, ValueError):
                pass
        return None

    def write(self, key: str, value) -> None:
        if not self.directory:
            return
        temporary = self.directory / f'.{key}.{uuid4().hex}.tmp'
        try:
            temporary.write_text(compact_json(value), encoding='utf-8')
            temporary.chmod(0o600)
            temporary.replace(self.directory / f'{key}.json')
        finally:
            temporary.unlink(missing_ok=True)


def consolidate_reviews(reviews: list[dict], *, limit: int, client, model: str, complete,
                        cache: ReviewCache, workers: int, on_batch=None) -> tuple[list[dict], dict]:
    original_chars = len(compact_json(reviews))
    current = reviews
    calls = 0
    for level in range(3):
        size = len(compact_json(current))
        if size <= limit:
            return current, dict(levels=level, batches=calls, original_characters=original_chars,
                                 synthesis_characters=size)
        batch_limit = min(BATCH_REVIEW_CHARS, max(1000, limit // 2))
        batches, batch, batch_chars = [], [], 0
        for index, review in enumerate(current):
            item = dict(review, review_id=f'r{index:04d}')
            item_chars = len(compact_json(item))
            if batch and batch_chars + item_chars > batch_limit:
                batches.append(batch)
                batch, batch_chars = [], 0
            batch.append(item)
            batch_chars += item_chars
        if batch:
            batches.append(batch)

        def reduce_batch(batch, *, cache_only=False):
            ids = {r['review_id'] for r in batch}
            evidence_ids = {r['review_id'] for r in batch if r.get('findings')}
            task_ids = {f['task_id'] for r in batch for f in r.get('findings', []) if f.get('task_id')}
            def validate(data):
                if len(data.get('covered_review_ids', [])) != len(ids) or set(data.get('covered_review_ids', [])) != ids:
                    raise ValueError('归并必须覆盖本批全部review_id，不得遗漏或添加。')
                findings = data.get('findings')
                if not isinstance(findings, list):
                    raise ValueError('findings必须为数组。')
                linked = {rid for f in findings for rid in f.get('source_review_ids', [])}
                if linked - ids or not evidence_ids.issubset(linked):
                    raise ValueError('每个有发现的原审查块都必须通过source_review_ids保留来源。')
                output_tasks = {f['task_id'] for f in findings if f.get('task_id')}
                if task_ids != output_tasks:
                    raise ValueError('归并不得遗漏或添加原审查的任务ID。')
                source_map = {r['review_id']: r for r in batch}
                for finding in findings:
                    if not isinstance(finding.get('implementation_details'), str) or not finding['implementation_details'].strip():
                        raise ValueError(f"任务{finding.get('task_id')}的implementation_details必须为具体说明字符串。")
                    if not finding.get('source_review_ids'):
                        raise ValueError(f"任务{finding.get('task_id')}必须关联本批source_review_ids。")
                    if not finding.get('evidence'):
                        # The original reviews can explicitly lack line-level
                        # evidence (e.g. an unimplemented optional feature).
                        # Attach real review provenance without inventing lines.
                        finding['evidence'] = [source_map[rid]['file'] +
                            f"（第{source_map[rid].get('chunk', 1)}块静态审查，未定位具体行号）"
                            for rid in finding['source_review_ids']]
                result = dict(covered_review_ids=sorted(ids), findings=findings,
                              dependencies=data.get('dependencies', []), uncertainties=data.get('uncertainties', []))
                input_size = len(compact_json(batch))
                if input_size > 3000 and len(compact_json(result)) >= input_size:
                    raise ValueError('归并输出没有缩短本批内容，请合并重复措辞，保留所有任务和来源。')
                return result

            prompt = """你负责归并已经完成的文件审查。全部原审查会单独保存，本次为综合评价准备紧凑证据。
按相同task_id合并重复事实；不同文件的差异、矛盾、缺陷、测试和证据局限必须保留，不能把生成器模板当成学生独立实现，也不据静态审查宣称运行成功。
每个输入review_id必须出现在covered_review_ids；每个有findings的输入还须至少被一个输出finding.source_review_ids引用。
保留输入中全部task_id及原始文件:行号/章节引用。不可用某一文件未出现功能推断整个项目没有实现；存在冲突时明确列出，不猜测消解。
每任务用简短段落总结设计及限制，不重复展开共同教师规则；输出尽量控制在6000字内。
输出JSON：{"covered_review_ids":[],"findings":[{"task_id":"原任务ID","stage_id":"原阶段ID","source_review_ids":[],
"implementation_details":"保留具体事实、差异和限制","evidence":["原始文件:行号/章节"],"strengths":[],"weaknesses":[],"tests":[],"questions":[]}],"dependencies":[],"uncertainties":[]}。
本批全部审查：""" + compact_json(batch)
            key = cache.key(dict(version=1, kind='consolidation', model=model, prompt=prompt, trust=TRUST_BOUNDARY))
            cached = cache.read(key)
            if cached:
                try:
                    return validate(cached)
                except (ValueError, KeyError, TypeError):
                    pass
            if cache_only:
                return dict(covered_review_ids=sorted(ids), original_reviews=batch)
            result = complete(client, model, [dict(role='system', content=TRUST_BOUNDARY), dict(role='user', content=prompt)],
                              validate, max_tokens=9000,
                              repair_instruction='只修复证据归并JSON，覆盖本批全部review_id和task_id，保留每块来源与文件引用。')
            cache.write(key, result)
            return result

        # Valid cached reductions can free enough space to carry other batches
        # verbatim. Prefer that lossless retry path over demanding another model
        # rewrite for every batch or discarding an unmergeable finding.
        preview = [dict(file=f'联合审查归并批次{level+1}-{i+1}', chunk=1,
                        **reduce_batch(batch, cache_only=True)) for i, batch in enumerate(batches)]
        preview_size = len(compact_json(preview))
        if preview_size <= limit:
            if on_batch:
                on_batch(len(batches), len(batches))
            return preview, dict(levels=level+1, batches=calls+len(batches), original_characters=original_chars,
                synthesis_characters=preview_size, reused_batches=sum('original_reviews' not in r for r in preview),
                original_batches=sum('original_reviews' in r for r in preview))

        reduced = []
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix='review-consolidation') as pool:
            for index, result in enumerate(pool.map(reduce_batch, batches)):
                reduced.append(dict(file=f'联合审查归并批次{level+1}-{index+1}', chunk=1, **result))
                if on_batch:
                    on_batch(index + 1, len(batches))
        calls += len(batches)
        if len(compact_json(reduced)) >= size:
            raise ValueError('审查归并未缩短材料，原始审查已缓存，可重试归并。')
        current = reduced
    size = len(compact_json(current))
    if size <= limit:
        return current, dict(levels=3, batches=calls, original_characters=original_chars, synthesis_characters=size)
    raise ValueError('审查归并仍超过输入预算，全部原始审查已缓存，可重试而不必重新上传。')
