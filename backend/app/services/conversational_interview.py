"""Bound the lesson while the model conducts genuine follow-up conversation."""
from __future__ import annotations

import re

from backend.app.services.interview import PlannedInterview, selected_option
from backend.app.services.assessment import render_main, explicitly_unknown
from backend.app.services.prompt_context import coaching_evidence
from backend.app.services.spoken_turns import feedback_statements, one_question


class ConversationalInterview(PlannedInterview):
    def __init__(self, plan: list[dict], coach, analysis: dict):
        super().__init__(plan)
        self.coach = coach
        self.analysis = analysis
        self.history: list[dict] = []
        self.assistance = "none"
        self.closing_feedback = ""
        self.feedback_events: list[dict] = []
        self.reflection_active = False
        policy = analysis.get("interview_policy", {})
        self.min_dialogue_rounds = policy.get("min_dialogue_rounds", 2)
        self.max_dialogue_rounds = policy.get("max_dialogue_rounds", 3)

    def progress(self) -> dict:
        return dict(super().progress(), interaction_style="socratic", min_dialogue_rounds=self.min_dialogue_rounds,
                    max_dialogue_rounds=self.max_dialogue_rounds, max_follow_ups_per_question=self.max_dialogue_rounds)

    def _remember(self, text: str) -> None:
        remember = getattr(self.coach, "remember_teacher_turn", None)
        if callable(remember):
            remember(text)

    def _issue_main(self, transition: str = "") -> str:
        question = self.plan[self.index]
        self.kind = "main"
        self.assistance = "none"
        if question.get("interview_focus") == "classroom_check":
            self.classroom_questions_asked += 1
        else:
            self.main_questions_asked += 1
        self.questions_asked += 1
        new_stage = self.index == 0 or self.plan[self.index - 1].get("stage_id") != question.get("stage_id")
        stage_label = {"phase1": "词法和语法分析", "phase2": "符号表和语义处理", "phase3": "中间代码", "phase4": "目标代码"}.get(question.get("stage_id"), "当前实现")
        intro = f"接下来聊聊{stage_label}。" if new_stage else ""
        if question.get("interview_focus") == "ai_reflection":
            intro = "最后聊聊AI使用与独立验证。"
        if question.get("interview_focus") == "classroom_check":
            chapter = question["classroom_context"]["chapter"]
            intro = f"先做一道第{chapter}章的课堂知识检查，用自己的话说说就好。"
        self.last_prompt = feedback_statements(transition) + intro + render_main(dict(question, question=one_question(question["question"])))
        self.history = [{"role": "assistant", "content": self.last_prompt}]
        self._remember(self.last_prompt)
        return self.last_prompt

    def _evidence(self, question: dict) -> str:
        return coaching_evidence(question, self.analysis)

    async def answer_interactively(self, text: str) -> str | None:
        if self.index >= len(self.plan):
            return None
        question = self.plan[self.index]
        if self.reflection_active:
            question = dict(question, category="ai_experience", interview_focus="ai_reflection",
                focus="AI使用与独立验证反思", question=question["reflection_follow_up"],
                question_type="open", options=[], correct_option=None, guidance_choices=[],
                learning_goal="借助建议时，自己也要检查它是否符合要解决的问题。")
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
        if self.reflection_active:
            # Retain the actual answer for the summary, then close without coaching.
            return self._advance("")
        if re.fullmatch(r"[\s，。！？]*(?:请|我们|直接|那就|这题|我想|帮我)*(?:跳过|下一题|下一个问题|不想回答)(?:吧|了|。|！|\s)*", text):
            return self._advance("这题先放一放，之后可以再回头看。")
        must_advance = self.follow_ups_used >= self.max_dialogue_rounds
        reflection_pending = bool(question.get("reflection_follow_up")) and not self.reflection_active
        reflection_next = reflection_pending and not must_advance and self.follow_ups_used >= 1
        reply = await self.coach.respond(question=question, history=self.history, evidence=self._evidence(question),
            interactions=self.follow_ups_used, must_advance=must_advance or reflection_next)
        reply.feedback = feedback_statements(reply.feedback)
        reply.question = one_question(reply.question)
        self.answer_events[-1]["understanding"] = reply.understanding
        self.answer_events[-1]["understanding_source"] = reply.source
        self.feedback_events.append(dict(question_id=question.get("id", ""), feedback=reply.feedback,
            understanding=reply.understanding, support=reply.support, source=reply.source,
            fallback_reason=getattr(reply, "fallback_reason", ""), after_answer=len(self.answer_events)))
        clear = reply.understanding == "clear" and not explicitly_unknown(text)
        if self.min_dialogue_rounds == 0 and reflection_pending and not must_advance and clear:
            reflection_next = True
        just_a_choice = is_choice and selected and len(text.strip()) < 12
        if not reflection_next and (must_advance or self.follow_ups_used >= self.min_dialogue_rounds and clear and not just_a_choice):
            return self._advance(reply.feedback)
        if reflection_next:
            self.reflection_active = True
            self.assistance = "none"
        elif reply.support == "explanation" or self.assistance == "explanation":
            self.assistance = "explanation"
        elif reply.support == "hint" or self.assistance == "hint":
            self.assistance = "hint"
        self.follow_ups_used += 1
        self.follow_up_questions_asked += 1
        self.questions_asked += 1
        self.kind = "dialogue"
        self.last_prompt = reply.feedback + ("最后一个问题。" + one_question(question["reflection_follow_up"]) if reflection_next else
            reply.question or "你为什么这样选？")
        self.history.append({"role": "assistant", "content": self.last_prompt})
        self._remember(self.last_prompt)
        return self.last_prompt

    def _advance(self, feedback: str) -> str | None:
        self.index += 1
        self.follow_ups_used = 0
        self.reflection_active = False
        if self.index >= len(self.plan):
            self.closing_feedback = feedback_statements(feedback)
            self._remember(self.closing_feedback)
            return None
        return self._issue_main(feedback)
