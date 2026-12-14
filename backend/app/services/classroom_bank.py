"""A saved, independently drawn classroom question precedes each new defense."""
from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import secrets

from backend.app.services.assessment import Question

BANK_PATH = Path(__file__).resolve().parents[3] / "data/question-banks/compiler-classroom.json"


def load_bank() -> dict:
    bank = json.loads(BANK_PATH.read_text(encoding="utf-8"))
    ids = set()
    if bank.get("id") != "compiler-classroom" or not bank.get("chapters"):
        raise ValueError("课堂题库无效")
    for chapter in bank["chapters"]:
        if len(chapter["questions"]) != 2:
            raise ValueError("课堂题库每章必须有两道题")
        for item in chapter["questions"]:
            if item["id"] in ids or not all(item.get(k) for k in ("question", "reference_answer", "hint", "pages")):
                raise ValueError("课堂题目缺少内容或编号重复")
            ids.add(item["id"])
    return bank


def draw_question(*, previous_question_ids: list[str] | None = None) -> dict:
    bank = load_bank()
    pairs = [(c, q) for c in bank["chapters"] for q in c["questions"]]
    ids = {q["id"] for _, q in pairs}
    used = set()
    last = None
    # Replay persisted draws in chronological order. Repeated historical draws
    # don't consume a second slot. Completed cycles start a fresh random pool.
    for qid in previous_question_ids or []:
        if qid not in ids:
            continue
        if used == ids:
            used.clear()
        used.add(qid)
        last = qid
    available = [pair for pair in pairs if pair[1]["id"] not in used]
    if not available:
        available = [pair for pair in pairs if pair[1]["id"] != last] or pairs
    chapter, item = secrets.choice(available)
    context = dict(bank_id=bank["id"], bank_version=bank["version"], chapter=chapter["number"],
        chapter_title=chapter["title"], source_file=chapter["source_file"], source_sha256=chapter["source_sha256"],
        pages=item["pages"], reference_answer=item["reference_answer"], hint=item["hint"], draw_policy="random_without_replacement")
    return Question(id=item["id"], stage_id="classroom", stage_name=f"课堂知识检查 · 第{chapter['number']}章",
        category="theory", interview_focus="classroom_check", focus=f"课堂知识：{chapter['title']}",
        learning_goal=item["reference_answer"], question=item["question"], classroom_context=context,
        follow_up_when_insufficient=[item["hint"]],
        sufficient_answer_criteria=["用自己的话说清参考答案中的基本意思即可，不要求背诵术语或课件原文",
            "仅评价本次实际回答；区分独立理解、提示后回想和复述老师答案"],
        evidence_hint=f"{chapter['source_file']} · PDF第{'、'.join(map(str,item['pages']))}页").model_dump()


def with_classroom_question(analysis: dict, *, previous_question_ids: list[str] | None = None) -> dict:
    """Idempotent within a round; a new snapshot gets its own draw."""
    policy = analysis.get("interview_policy", {})
    if policy.get("plan_version", 0) < 10 or policy.get("classroom_check", {}).get("bank_id") != "compiler-classroom":
        return analysis
    if any(q.get("interview_focus") == "classroom_check" for q in analysis.get("question_plan", [])):
        return analysis
    result = deepcopy(analysis)
    question = draw_question(previous_question_ids=previous_question_ids)
    result["question_plan"] = [question, *result.get("question_plan", [])]
    result["classroom_check"] = dict(question_id=question["id"], **question["classroom_context"])
    return result
