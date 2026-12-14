"""Bounded logic interview: main questions and recall choices have separate budgets."""
from __future__ import annotations

import re
from backend.app.services.assessment import explicitly_unknown, render_choice, render_main


def selected_option(text: str, options: list[str]) -> str | None:
    letters = set(re.findall(r"(?<![a-z])([abcd])(?![a-z])", text, re.I))
    if len(letters) == 1:
        value = letters.pop().upper()
        return value if ord(value) - 65 < len(options) else None
    if len(letters) > 1:
        return None
    numbered = [index for index, pattern in enumerate([
        r"第?一(?:个|项|种)|选一|一号|第一$", r"第?二(?:个|项|种)|选二|二号|第二$",
        r"第?三(?:个|项|种)|选三|三号|第三$", r"第?四(?:个|项|种)|选四|四号|第四$"][:len(options)])
        if re.search(pattern, text)]
    if numbered:
        return chr(65 + numbered[0]) if len(numbered) == 1 else None
    stripped = re.sub(r"[\s，。,.！!？?]", "", text)
    if stripped in {str(i + 1) for i in range(len(options))}:
        return chr(64 + int(stripped))
    matches = [index for index, option in enumerate(options) if option in text]
    return chr(65 + matches[0]) if len(matches) == 1 else None


class PlannedInterview:
    def __init__(self, plan: list[dict]):
        self.plan = plan[:24]
        self.index = 0
        self.follow_ups_used = 0
        self.main_questions_asked = 0
        self.classroom_questions_asked = 0
        self.follow_up_questions_asked = 0
        self.questions_asked = 0
        self.answer_events: list[dict] = []
        self.last_prompt = ""
        self.kind = "main"

    def progress(self) -> dict:
        question = self.plan[min(self.index, len(self.plan) - 1)] if self.plan else {}
        sid = question.get("stage_id", "")
        global_reflection = question.get("interview_focus") == "ai_reflection"
        def same_group(item):
            return ((item.get("interview_focus") == "ai_reflection") if global_reflection else
                    item.get("stage_id", "") == sid and item.get("interview_focus") != "ai_reflection")
        classroom_count = sum(q.get("interview_focus") == "classroom_check" for q in self.plan)
        return dict(main_questions_asked=self.main_questions_asked, total_main_questions=len(self.plan) - classroom_count,
                    classroom_questions_asked=self.classroom_questions_asked, total_classroom_questions=classroom_count,
                    question_source="classroom" if question.get("interview_focus") == "classroom_check" else "report",
                    follow_up_questions_asked=self.follow_up_questions_asked, questions_asked=self.questions_asked,
                    stage_id=sid, stage_name="全局AI使用与独立验证反思" if global_reflection else question.get("stage_name", ""),
                    stage_main_questions=sum(same_group(q) for q in self.plan),
                    stage_main_questions_asked=sum(same_group(q) for q in self.plan[:self.index + 1]),
                    question_kind=self.kind, question_id=question.get("id", ""),
                    follow_ups_this_question=self.follow_ups_used, max_follow_ups_per_question=3,
                    follow_ups_count_as_main=False)

    def _issue_main(self, transition: str = "") -> str:
        question = self.plan[self.index]
        self.kind = "main"
        if question.get("interview_focus") == "classroom_check":
            self.classroom_questions_asked += 1
        else:
            self.main_questions_asked += 1
        self.questions_asked += 1
        stage_number = sum(q.get("stage_id", "") == question.get("stage_id", "") for q in self.plan[:self.index + 1])
        stage_label = {"phase1": "阶段一", "phase2": "阶段二", "phase3": "阶段三", "phase4": "阶段四"}.get(question.get("stage_id"), "")
        label = ("最后聊聊AI使用与独立验证。" if question.get("interview_focus") == "ai_reflection" else
                 f"{stage_label}，第{stage_number}个主问题。")
        self.last_prompt = f"{transition}{label}{render_main(question)}"
        return self.last_prompt

    def start(self) -> str:
        if not self.plan:
            raise ValueError("没有可用的主问题")
        return self._issue_main()

    def _next(self) -> str | None:
        self.index += 1
        self.follow_ups_used = 0
        if self.index >= len(self.plan):
            return None
        return self._issue_main("好的，我们继续下一道主问题。")

    def answer(self, text: str) -> str | None:
        if self.index >= len(self.plan):
            return None
        question = self.plan[self.index]
        choices = question.get("guidance_choices", [])[:3]
        selected = correct = None
        if self.kind == "main" and question.get("question_type") == "choice":
            selected = selected_option(text, question["options"])
            correct = selected == question["correct_option"] if selected and question.get("correct_option") else None
        if self.kind == "hint" and choices and self.follow_ups_used <= len(choices):
            cue = choices[self.follow_ups_used - 1]
            selected = selected_option(text, cue["options"])
            correct = selected == cue["correct_option"] if selected else None
        self.answer_events.append(dict(question_id=question.get("id", ""), stage_id=question.get("stage_id", ""),
            category=question.get("category", "implementation"), kind=self.kind, guidance_level=self.follow_ups_used,
            question_type=question.get("question_type", "open") if self.kind == "main" else "open",
            choice_evaluation=question.get("choice_evaluation", "knowledge"),
            options=question.get("options", []) if self.kind == "main" else [],
            selected_option=selected, choice_correct=correct, question=self.last_prompt, answer=text))
        if re.search(r"跳过|下一题|下一个问题|不想回答", text):
            return self._next()
        unsure = explicitly_unknown(text) or (len(text) < 80 and bool(re.search(
            r"我.{0,6}(?:不知道|不太会|不太了解|不懂|不清楚|没听懂)|答不上来", text)))
        meaningful_explanation = len(re.sub(r"[\s，。,.!?！？]", "", text)) >= 12 and not unsure
        if self.kind == "main" and not unsure and len(text.strip()) >= 4:
            return self._next()
        if self.kind == "hint" and (meaningful_explanation and correct is not False or
                                     correct is True and self.follow_ups_used >= 2):
            return self._next()
        prompts = [render_choice(cue) for cue in choices] or question.get("follow_up_when_insufficient", [])[:3]
        if self.follow_ups_used < len(prompts):
            self.follow_ups_used += 1
            self.follow_up_questions_asked += 1
            self.questions_asked += 1
            self.kind = "hint"
            self.last_prompt = f"我们用第{self.follow_ups_used}个选择题提示回想一下。" + prompts[self.follow_ups_used - 1]
            return self.last_prompt
        return self._next()
