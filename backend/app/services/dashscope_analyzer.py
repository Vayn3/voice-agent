from __future__ import annotations

import json
import hashlib
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Callable

from openai import APIConnectionError, APITimeoutError, AuthenticationError, OpenAI, RateLimitError
from pydantic import BaseModel, Field

from backend.app.models import SystemConfigIn
from backend.app.services.assessment import compiler_coverage_threshold, finalize_assessment, validate_analysis
from backend.app.services.prompt_context import recorded_coverage
from backend.app.services.review_bundle import ReviewCache, consolidate_reviews
from backend.app.services.prompt_templates import (
    TRUST_BOUNDARY, build_report_analysis_prompt, build_review_prompt,
    build_voice_prompt, build_voice_qa_summary_prompt, complete_question_plan,
)
from backend.app.services.submission_files import (
    DOCUMENT_EXTENSIONS, MAX_TEXT_CHARS, SubmissionError, decode_source, public_files, read_legacy_doc,
)

logger = logging.getLogger("uvicorn.error.analysis")
CHUNK_CHARS = 24_000
MAX_REVIEW_CHARS = 180_000
MAX_JOINT_SOURCE_CHARS = 100_000
REVIEW_WORKERS = 4


class FileReview(BaseModel):
    findings: list[dict[str, Any]]
    dependencies: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)


def analysis_error_message(exc: Exception) -> str:
    """Distinguish a saved upload from a failed external analysis request."""
    prefix = "文件已接收，AI分析失败："
    if isinstance(exc, APITimeoutError):
        return prefix + "连接模型服务超时，请检查网络和系统代理后重试。"
    if isinstance(exc, APIConnectionError):
        causes = []
        cause = exc
        while cause is not None and len(causes) < 10:
            causes.append(str(cause).lower())
            cause = cause.__cause__
        if any("ssl" in text or "tls" in text for text in causes):
            return prefix + "模型服务的HTTPS连接中断（TLS握手失败），请检查系统代理、VPN和网络后重试。"
        return prefix + "无法连接模型服务，请检查网络和系统代理后重试。"
    if isinstance(exc, AuthenticationError):
        return prefix + "模型服务鉴权失败，请检查系统配置中的API Key及服务地域。"
    if isinstance(exc, RateLimitError):
        return prefix + "模型服务限流或额度不足，请检查服务额度或稍后重试。"
    return prefix + str(exc)


def _client(config: SystemConfigIn) -> OpenAI:
    return OpenAI(api_key=config.dashscope_api_key, base_url=config.dashscope_base_url, timeout=180, max_retries=2)


def _json_completion(client: OpenAI, model: str, messages: list[dict],
                     validator: Callable[[dict], dict], max_tokens: int = 12_000,
                     repair_instruction: str = "保持教师任务ID并覆盖全部所选阶段和任务，不省略字段。") -> dict:
    conversation = list(messages)
    for attempt in range(2):
        started = time.monotonic()
        options = {}
        if model.lower().startswith("qwen"):
            options["response_format"] = {"type": "json_object"}
        if model.startswith(("qwen3.5", "qwen3.6", "qwen3.7", "qwen3.8")):
            options["extra_body"] = {"enable_thinking": False}
        response = client.chat.completions.create(model=model, messages=conversation, max_tokens=max_tokens, **options)
        logger.info("Analysis model=%s attempt=%s elapsed_s=%.2f tokens=%s", model, attempt + 1,
                    time.monotonic() - started, getattr(getattr(response, "usage", None), "total_tokens", None))
        choice = response.choices[0]
        content = choice.message.content or ""
        try:
            if choice.finish_reason == "length":
                raise ValueError("模型输出超长被截断，请精简重复材料后重试。")
            stripped = content.strip()
            if stripped.startswith("```"):
                stripped = stripped.split("\n", 1)[1].rsplit("```", 1)[0].strip()
            data = json.loads(stripped)
            if not isinstance(data, dict):
                raise ValueError("模型输出不是JSON对象。")
            return validator(data)
        except (ValueError, TypeError, KeyError) as exc:
            if attempt:
                raise RuntimeError(f"模型分析格式/覆盖校验失败：{exc}") from exc
            conversation.extend([
                {"role": "assistant", "content": content},
                {"role": "user", "content": f"输出校验失败：{exc}。重新输出完整JSON。{repair_instruction}"},
            ])
    raise RuntimeError("未获取有效模型分析。")


def source_chunks(content: str) -> list[str]:
    """Every character is included; line labels survive boundaries, including very long lines."""
    chunks: list[str] = []
    current = ""
    for number, line in enumerate(content.splitlines(keepends=True), 1):
        # Long generated/source lines are subdivided, not discarded.
        for start in range(0, len(line), CHUNK_CHARS - 80):
            label = f"L{number}" + (f"[字符{start + 1}起]" if start else "")
            piece = f"{label}: {line[start:start + CHUNK_CHARS - 80]}"
            if len(current) + len(piece) > CHUNK_CHARS:
                chunks.append(current)
                current = ""
            current += piece if piece.endswith(("\n", "\r")) else piece + "\n"
    if current:
        chunks.append(current)
    return chunks


def _manifest(file_path: Path, submission_files: list[dict] | None) -> list[dict]:
    if submission_files:
        return submission_files
    return [dict(name=file_path.name, stored_path=str(file_path), kind="document", size=file_path.stat().st_size)]


def analyze_report_file(*, file_path: Path, student_name: str, course_name: str, assignment_name: str,
                        assignment_requirements: str = "", config: SystemConfigIn,
                        submission_files: list[dict] | None = None, assignment_spec: dict | None = None,
                        stage_id: str = "all", progress_callback: Callable[[dict], None] | None = None,
                        review_cache_dir: Path | None = None) -> dict[str, Any]:
    started = time.monotonic()
    client = _client(config)
    cache = ReviewCache(review_cache_dir)
    spec = assignment_spec or {}
    manifest = _manifest(file_path, submission_files)
    reviews: list[dict] = []
    coverage: list[dict] = []
    text_chars = 0
    joint_sources: list[str] = []
    review_prompt = build_review_prompt(spec, stage_id, assignment_requirements)
    jobs: list[dict] = []
    total_files = sum(item["kind"] != "excluded" for item in manifest)

    def progress(phase: str, **details: Any) -> None:
        if progress_callback:
            progress_callback(dict(phase=phase, total_files=total_files,
                                   elapsed_seconds=round(time.monotonic() - started), **details))

    progress("preparing", completed_files=0, completed_chunks=0)
    for item in manifest:
        if item["kind"] == "excluded":
            coverage.append(dict(name=item["name"], status="excluded", reason=item["reason"]))
            continue
        path = Path(item["stored_path"])
        suffix = path.suffix.lower()
        document = suffix in DOCUMENT_EXTENSIONS - {".doc"}
        if document:
            blocks = [None]
        else:
            content = read_legacy_doc(path) if suffix == ".doc" else decode_source(path.read_bytes(), item["name"])
            if not content.strip():
                raise SubmissionError(f"{item['name']} 未提取到可读内容。")
            text_chars += len(content)
            if text_chars > MAX_TEXT_CHARS:
                raise SubmissionError("可读内容超过120万字符，请精简重复材料后重试，不能静默截断。")
            blocks = source_chunks(content)
            joint_sources.append(f"文件：{item['name']}（全部源码/文本，已逐块审查）\n" + "".join(blocks))
        for index, block in enumerate(blocks):
            jobs.append(dict(item=item, block=block, chunk=index + 1, chunks=len(blocks), document=document))
        coverage.append(dict(name=item["name"], status="reviewed", chunks=len(blocks),
                             sha256=item.get("sha256"), mode="document_extract" if document else "full_text"))

    def review_job(job: dict) -> dict:
        item = job["item"]
        content_hash = cache.key(job['block']) if job['block'] is not None else hashlib.sha256(Path(item['stored_path']).read_bytes()).hexdigest()
        key = cache.key(dict(version=1, kind='file', prompt=review_prompt, trust=TRUST_BOUNDARY,
            file=item['name'], content=content_hash, chunk=job['chunk'], chunks=job['chunks'],
            document=job['document'], text_model=config.dashscope_text_model, code_model=config.dashscope_code_model))
        cached = cache.read(key)
        if cached:
            try:
                reviewed = FileReview.model_validate(cached).model_dump()
                return dict(file=item['name'], chunk=job['chunk'], **reviewed)
            except (ValueError, TypeError):
                pass
        document_id = None
        try:
            if job["document"]:
                with Path(item["stored_path"]).open("rb") as handle:
                    document_id = client.files.create(file=handle, purpose="file-extract").id
            messages = [{"role": "system", "content": TRUST_BOUNDARY}]
            if document_id:
                messages.append({"role": "system", "content": f"fileid://{document_id}"})
            messages.append({"role": "user", "content": review_prompt +
                f"\n文件：{item['name']}；块 {job['chunk']}/{job['chunks']}\n待评材料：\n" +
                (job["block"] or "读取所附完整文件。")})
            model = config.dashscope_text_model if document_id else config.dashscope_code_model
            reviewed = _json_completion(client, model, messages,
                                       lambda d: FileReview.model_validate(d).model_dump(), max_tokens=6000)
            cache.write(key, reviewed)
            return dict(file=item["name"], chunk=job["chunk"], **reviewed)
        finally:
            if document_id:
                try:
                    client.files.delete(document_id)
                except Exception:
                    logger.warning("Failed to delete remote analysis file %s", document_id)

    progress("reviewing", completed_files=0, completed_chunks=0, total_chunks=len(jobs))
    ordered_reviews: dict[int, dict] = {}
    remaining = {item["name"]: len([job for job in jobs if job["item"]["name"] == item["name"]])
                 for item in manifest if item["kind"] != "excluded"}
    with ThreadPoolExecutor(max_workers=REVIEW_WORKERS, thread_name_prefix="submission-review") as pool:
        futures = {pool.submit(review_job, job): index for index, job in enumerate(jobs)}
        try:
            for future in as_completed(futures):
                index = futures[future]
                reviewed = future.result()
                ordered_reviews[index] = reviewed
                remaining[reviewed["file"]] -= 1
                progress("reviewing", completed_files=sum(value == 0 for value in remaining.values()),
                         completed_chunks=len(ordered_reviews), total_chunks=len(jobs), last_file=reviewed["file"])
                logger.info("Review progress %s/%s file=%s chunk=%s", len(ordered_reviews), len(jobs),
                            reviewed["file"], reviewed["chunk"])
        except Exception:
            for future in futures:
                future.cancel()
            raise
    reviews = [ordered_reviews[index] for index in range(len(jobs))]
    review_elapsed = time.monotonic() - started
    progress("synthesizing", completed_files=total_files, completed_chunks=len(jobs), total_chunks=len(jobs))
    synthesis_reviews, consolidation = consolidate_reviews(reviews, limit=MAX_REVIEW_CHARS, client=client,
        model=config.dashscope_code_model, complete=_json_completion, cache=cache, workers=REVIEW_WORKERS,
        on_batch=lambda done, total: progress('synthesizing', completed_files=total_files,
            completed_chunks=len(jobs), total_chunks=len(jobs), consolidation_completed=done, consolidation_total=total))

    prompt = build_report_analysis_prompt(student_name=student_name, course_name=course_name,
                assignment_name=assignment_name, assignment_requirements=assignment_requirements,
                assignment_spec=spec, stage_id=stage_id)
    joint_text = "\n\n".join(joint_sources)
    include_joint_source = bool(joint_text) and len(joint_text) <= MAX_JOINT_SOURCE_CHARS
    source_evidence = ("\n供联合核对的全部源码/文本（不含文档原件，文档见完整审查记录）：\n" + joint_text
                       if include_joint_source else "\n原始源码较长或仅有文档，联合结论依据全部逐块审查记录；不得将未重复粘贴源码称为未提交源码。")
    analysis = _json_completion(client, config.dashscope_code_model, [
        {"role": "system", "content": TRUST_BOUNDARY},
        {"role": "user", "content": prompt + "\n完整文件清单：" + json.dumps(public_files(manifest), ensure_ascii=False) +
         "\n全部文件审查记录：" + json.dumps(synthesis_reviews, ensure_ascii=False) + source_evidence},
    ], lambda d: validate_analysis(d, spec, stage_id), max_tokens=16_000)
    progress_mode = analysis.get("grading_policy", {}).get("version") == 2
    analysis["question_plan"] = complete_question_plan(analysis["question_plan"], course_name, progress_mode=progress_mode)
    analysis["voice_qa_prompt"] = build_voice_prompt(analysis, course_name)
    analysis["coverage_threshold"] = compiler_coverage_threshold(analysis["question_plan"], spec) if progress_mode else dict(
        required_high_priority_completed=True, max_follow_ups_per_question=1, max_questions=10)
    analysis["file_coverage"] = coverage
    analysis["file_reviews"] = reviews
    if consolidation['levels']:
        analysis['review_summaries'] = synthesis_reviews
    if spec.get("interview", {}).get("plan_version", 0) >= 6:
        from backend.app.services.assessment import compiler_question_plan
        from backend.app.services.report_interview import refine_report_plan
        analysis["question_plan"] = compiler_question_plan(analysis, spec)
        analysis = refine_report_plan(analysis, config)
    analysis["_meta"] = dict(model=config.dashscope_code_model, document_model=config.dashscope_text_model,
                             stage_id=stage_id, reviewed_files=sum(c["status"] == "reviewed" for c in coverage),
                             review_chunks=len(reviews), source_characters=text_chars,
                             review_workers=REVIEW_WORKERS, review_elapsed_seconds=round(review_elapsed, 2),
                             elapsed_seconds=round(time.monotonic() - started, 2),
                             joint_source_characters=len(joint_text) if include_joint_source else 0,
                             analysis_mode="全部可读内容静态审查，未执行学生程序；文档解析质量需结合证据核实")
    analysis['_meta']['review_consolidation'] = consolidation
    return analysis


def summarize_voice_qa(*, file_path: Path, student_name: str, course_name: str, assignment_name: str,
                       assignment_requirements: str = "", report_analysis: dict[str, Any] | None,
                       qa_records: list[dict], config: SystemConfigIn) -> dict[str, Any]:
    analysis = {k: v for k, v in (report_analysis or {}).items() if k not in
                {"voice_qa_summary", "final_assessment", "voice_qa_prompt", "previous_interviews",
                 "voice_interview_history", "legacy_evaluation", "interview_policy_updated"}}
    if not analysis.get("file_reviews") and not analysis.get("stage_assessments"):
        # Older sessions only stored a brief and questions. Recover the original material
        # while retaining the plan that was actually used in their oral defense.
        recovered = analyze_report_file(file_path=file_path, student_name=student_name,
                    course_name=course_name, assignment_name=assignment_name,
                    assignment_requirements=assignment_requirements, config=config)
        analysis["file_reviews"] = recovered["file_reviews"]
        analysis["file_coverage"] = recovered["file_coverage"]
        analysis["report_brief"] = recovered["report_brief"]
    # The prompt projects a single copy of task verdicts and actual QA; keep the
    # full original analysis here for deterministic evidence/score validation.
    prompt = build_voice_qa_summary_prompt(student_name=student_name, course_name=course_name,
            assignment_name=assignment_name, assignment_requirements=assignment_requirements,
            report_analysis=json.dumps(analysis, ensure_ascii=False),
            qa_records=json.dumps(qa_records, ensure_ascii=False))
    known_coverage = recorded_coverage(analysis, qa_records)
    def validate_summary(data: dict) -> dict:
        if known_coverage is not None:
            data = dict(data, question_coverage=known_coverage)
        return finalize_assessment(data, analysis.get("question_plan", []), qa_records,
                                   analysis.get("scoring_scope", "当前作业"), analysis=analysis)

    return _json_completion(_client(config), config.dashscope_code_model, [
        {"role": "system", "content": TRUST_BOUNDARY}, {"role": "user", "content": prompt},
    ], validate_summary, repair_instruction="仅修复总结评分格式与证据引用，不新增材料审查或问题。合法ID非空的维度必须给分，证据只能逐字填写本维度合法ID；合法ID为空则null和not_assessed。")
