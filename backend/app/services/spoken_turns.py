"""Keep teacher feedback declarative and each spoken turn focused on one ask."""
from __future__ import annotations

import re

FIXED_OPENING = re.compile(r"^(?:你(?:刚才)?提到(?:了)?|你刚才说(?:到)?|听到你说)")
ASK = re.compile(r"你(?:是|会|能|想|打算|觉得|认为|准备|愿意|希望)?[^。！？!?]{0,10}(?:怎么|怎样|为什么|什么|哪个|哪种|哪一|是否|有没有)|"
    r"(?:为什么|怎么|怎样|如何|什么|哪(?:个|种|一|些|部分)|能否|能不能|可不可以|请(?:你)?(?:说|解释|举|比较|说明))|[吗呢]$|"
    r"(?:先|再|也|并|然后)(?:请你)?(?:说说|讲讲|解释|举例|说明)|^(?:说说|讲讲|解释|比较|说明|举例)")
FEEDBACK_ASK = re.compile(r"请(?:你)?(?:说|解释|举|比较|说明)|"
    r"(?:你|您)(?:能否|能不能|可不可以|觉得|认为|是想|打算|准备)?[^，。！？!?]{0,12}(?:怎么|怎样|为什么|什么|哪|是否|有没有)|"
    r"(?:先|再|然后)(?:请你)?(?:说说|讲讲|解释|举例|说明)|对吧|是不是|[吗呢]$")
EXAMPLE_REQUEST = re.compile(r"(?:请|你|能|可以|再|试着|不妨)[^。！？!?]{0,14}(?:举|给|用|找)[^。！？!?]{0,8}(?:最小|最简单|简单|小)(?:的)?(?:例子|样例|输入)")


def feedback_statements(text: str) -> str:
    """Don't carry a model's extra question into a transition to the next main."""
    sentences = re.findall(r"[^。！？!?；;\n]+[。！？!?；;]?", text.strip())
    kept = []
    for sentence in sentences:
        sentence = sentence.strip()
        if FIXED_OPENING.search(sentence):
            # Preserve the actual comment after a stock quoted-answer preface.
            sentence = re.split(r"[，,]", sentence, maxsplit=1)[-1] if re.search(r"[，,]", sentence) else ""
        if not sentence:
            continue
        interrogative = "？" in sentence or "?" in sentence or FEEDBACK_ASK.search(sentence.rstrip("。！!；;"))
        if interrogative or EXAMPLE_REQUEST.search(sentence):
            # A useful statement may precede an embedded question in the same
            # sentence. Keep only clauses before the first invitation to answer.
            clauses = re.split(r"[，,]", sentence)
            prefix = []
            for clause in clauses[:-1]:
                if FEEDBACK_ASK.search(clause) or EXAMPLE_REQUEST.search(clause):
                    break
                prefix.append(clause)
            if prefix:
                kept.append("，".join(prefix).rstrip("，,") + "。")
            continue
        kept.append(sentence.rstrip("；;") + ("。" if sentence[-1:] not in "。！!" else ""))
    return "".join(kept)


def one_question(text: str) -> str:
    """Keep the first ask, including a binary choice, and drop a second ask."""
    text = text.strip()
    if not text:
        return ""
    end = re.search(r"[？?]", text)
    options = ""
    if end:
        tail = text[end.end():]
        if re.match(r"\s*A[，,、.．]", tail) and re.search(r"B[，,、.．]", tail) and not re.search(r"[？?]", tail):
            options = tail
        text = text[:end.end()]
    setting, separator, ask = text.rstrip("。").rpartition("。")
    if separator and ask.strip():
        setting = feedback_statements(setting)
        text = ask.strip()
    else:
        setting = ""
    # A single question mark can still hide two independent requests.
    clauses = re.split(r"([，,；;]|另外|同时|并且|然后再|以及)", text)
    assembled = ""
    found_ask = False
    for part in clauses:
        has_ask = not re.match(r"^(?:如果|假如|假设|当|既然|比如|例如)", part.strip()) and bool(ASK.search(part.rstrip("？?")))
        if has_ask and found_ask:
            break
        assembled += part
        found_ask = found_ask or has_ask
    assembled = re.sub(r"(?:[，,；;]|另外|同时|并且|然后再|以及)+$", "", assembled)
    return setting + (assembled if assembled.endswith(("？", "?")) else assembled.rstrip("。") + "？") + options
