"""Bound the lesson while the model conducts genuine follow-up conversation."""
from __future__ import annotations

import re

from backend.app.services.interview import PlannedInterview, selected_option
from backend.app.services.assessment import render_main
from backend.app.services.prompt_context import coaching_evidence


class ConversationalInterview(PlannedInterview):
    def __init__(self, plan: list[dict], coach, analysis: dict):
        super().__init__(plan)
        self.coach = coach
        self.analysis = analysis
        self.history: list[dict] = []
        self.assistance = "none"
        self.closing_feedback = ""
        self.feedback_events: list[dict] = []

    def progress(self) -> dict:
        return dict(super().progress(), interaction_style="socratic", min_dialogue_rounds=2, max_dialogue_rounds=3)

    def _issue_main(self, transition: str = "") -> str:
        question = self.plan[self.index]
        self.kind = "main"
        self.assistance = "none"
        self.main_questions_asked += 1
        self.questions_asked += 1
        new_stage = self.index == 0 or self.plan[self.index - 1].get("stage_id") != question.get("stage_id")
        stage_label = {"phase1": "词法和语法分析", "phase2": "符号表和语义处理", "phase3": "中间代码", "phase4": "目标代码"}.get(question.get("stage_id"), "当前实现")
        intro = f"接下来聊聊{stage_label}。" if new_stage else "换个小角度想一想。"
        self.last_prompt = transition + intro + render_main(question)
        self.history = [{"role": "assistant", "content": self.last_prompt}]
        return self.last_prompt

    def _evidence(self, question: dict) -> str:
        return coaching_evidence(question, self.analysis)

    async def answer_interactively(self, text: str) -> str | None:
        if self.index >= len(self.plan):
            return None
        question = self.plan[self.index]
        is_choice = self.kind == "main" and question.get("question_type") == "choice"
        selected = selected_option(text, question["options"]) if is_choice else None
        self.answer_events.append(dict(question_id=question.get("id", ""), stage_id=question.get("stage_id", ""),
            category=question.get("category", "implementation"), kind=self.kind, guidance_level=self.follow_ups_used,
            assistance=self.assistance, question_type="choice" if is_choice else "open",
            choice_evaluation=question.get("choice_evaluation", "knowledge"),
            options=question.get("options", []) if is_choice else [], selected_option=selected,
            choice_correct=selected == question.get("correct_option") if selected and question.get("correct_option") else None,
            question=self.last_prompt, answer=text))
        self.history.append({"role": "user", "content": text[:1200]})
        if re.fullmatch(r"[\s，。！？]*(?:请|我们|直接|那就|这题|我想|帮我)*(?:跳过|下一题|下一个问题|不想回答)(?:吧|了|。|！|\s)*", text):
            return self._advance("这题先放一放，之后可以再回头看。")
        must_advance = self.follow_ups_used >= 3
        reply = await self.coach.respond(question=question, history=self.history, evidence=self._evidence(question),
            interactions=self.follow_ups_used, must_advance=must_advance)
        self.answer_events[-1]["understanding"] = reply.understanding
        self.answer_events[-1]["understanding_source"] = reply.source
        self.feedback_events.append(dict(question_id=question.get("id", ""), feedback=reply.feedback,
            understanding=reply.understanding, support=reply.support, source=reply.source, after_answer=len(self.answer_events)))
        if must_advance or self.follow_ups_used >= 2 and reply.understanding == "clear":
            return self._advance(reply.feedback)
        if reply.support == "explanation" or self.assistance == "explanation":
            self.assistance = "explanation"
        elif reply.support == "hint" or self.assistance == "hint":
            self.assistance = "hint"
        self.follow_ups_used += 1
        self.follow_up_questions_asked += 1
        self.questions_asked += 1
        self.kind = "dialogue"
        self.last_prompt = reply.feedback + reply.question
        self.history.append({"role": "assistant", "content": self.last_prompt})
        return self.last_prompt

    def _advance(self, feedback: str) -> str | None:
        self.index += 1
        self.follow_ups_used = 0
        if self.index >= len(self.plan):
            self.closing_feedback = feedback
            return None
        return self._issue_main(feedback)
