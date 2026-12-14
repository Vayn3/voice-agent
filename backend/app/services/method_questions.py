"""Plain-language method and concept questions, grounded by saved report context."""
from __future__ import annotations

import re
import json

CODE_DETAIL = re.compile(r"\b(?:yy\w+|opn[12]|ASTNode|NewTemp|EnterScope)\b|\b\w+\.(?:c|h|l|y)\b|"
    r"[A-Za-z_]\w*\s*\(|结构体|指针|字段|内存偏移|调用约定|活跃区间|寄存器编号|指令编码|函数签名|哪一行", re.I)
TECHNICAL_QUESTION = re.compile(r"哈希|链表|作用域|三地址码|四元式|正规式|正则|自动机|状态机|最长匹配|科学计数|硬编码|字节|内存地址|"
    r"临时变量|寄存器|汇编|参数列表|数据结构|拼字符串|浮点|自增|自减|最长.{0,4}字符串|规则顺序|\b(?:Flex|Bison|Yacc|LLVM|GCC)\b|"
    r"为什么没|为何没|你只|补上缺失|帮谁省事", re.I)

# Each tuple describes an ordinary explanation, a small uncertainty to explore,
# and one basic distinction. It never claims that the student's program ran.
BANK = {
    "p1-lexer": ("你是怎么把程序里的名字和数字分开的？", "遇到一个不认识的符号，你希望怎么提醒？",
        "先把每个词认清楚，后面才能看懂整句话。", "分词这一步主要做什么？", ["认出名字、数字这些词", "把整段程序运行一遍"]),
    "p1-parser": ("你怎么判断一句程序的写法对不对？", "少了一个括号时，你会怎样帮人找到问题？",
        "先认出每个词，再看它们能不能组成一句话。", "认出每个词以后，还需要检查什么？", ["这些词能不能组成一句话", "每个变量最后算出几"]),
    "p1-ast": ("你为什么把程序的处理过程画成一棵树？", "一个算式有好几步，你怎么判断先算哪一步？",
        "用树看清一段程序的层次和先后关系。", "把程序画成树，主要是为了看清什么？", ["程序里各部分的关系", "每个字占了多少空间"]),
    "p1-language": ("你想让自己设计的语言能做哪些事？", "哪些写法是你还没有想清楚的？",
        "语言规则说明允许怎样写、每种写法是什么意思。", "先说清一种语言的规则，主要是为了什么？", ["让写法和含义有共同标准", "让程序不用检查就能运行"]),
    "p2-symbols": ("程序里的变量，你是怎样记住它们的信息的？", "同一个变量再次出现，你怎么知道它是谁？",
        "把变量信息记下来，后面用到时才能查到。", "记住变量信息，主要是为了什么？", ["后面用到时能查到它", "把程序中的字符重新分词"]),
    "p2-semantics": ("你怎样找出写法没错、意思却不合理的地方？", "一个变量还没定义就拿来用，你会怎么办？",
        "写法正确，不一定代表使用变量和数据的方法合理。", "一句程序写法正确，就一定合理吗？", ["不一定，还要看变量怎么用", "一定，写法对就没有问题"]),
    "p2-interpreter": ("你是怎么一步步算出小程序结果的？", "要知道一个算式算得对不对，你会怎么检查？",
        "按程序的意思一步步处理，才能得到预期结果。", "一步步解释执行程序，主要是在做什么？", ["按每一步的意思算出结果", "只检查程序的字有没有写错"]),
    "p2-error-coverage": ("你主要检查了哪些容易写错的情况？", "你最想再试哪一种错误，看看能不能发现？",
        "不同错误要用不同的小例子检查，不能只看正常情况。", "只试正常输入，能说明错误检查做好了吗？", ["不能，还要试容易出错的情况", "能，正常输入对就够了"]),
    "p3-ir": ("你为什么先做中间结果，再做后面的处理？", "你怎样知道中间结果没有把原来的意思弄错？",
        "中间结果要保留原来的意思，让后面的处理更容易。", "为什么先做一份中间结果？", ["让后面的处理更容易衔接", "省去对程序含义的检查"]),
    "p4-registers": ("算到一半的结果，你是怎么暂时存起来的？", "好几个结果后面都要用，你怎样避免弄混？",
        "暂存结果是为了后面还能取到，不能提前把要用的结果丢掉。", "为什么有的计算结果要先存起来？", ["后面的计算还会用到", "存起来就不需要再检查了"]),
    "p4-target": ("你怎么把前面的结果变成最后能运行的内容？", "要确认最后结果没错，你会先试哪种小程序？",
        "最后生成的内容应和原程序表达同一个意思。", "怎样看最后生成的内容有没有把意思弄错？", ["用小例子比较预期和实际结果", "只看生成的内容有多少行"]),
}

DEFAULT = ("你这部分主要用了什么办法？", "这部分哪一步你最没把握？",
           "先说清要解决什么问题，再核对各步之间的关系。", "检查一个办法是否合适，先看什么？", ["能不能解决眼前的问题", "写出来看上去够不够复杂"])
METHOD_CHOICES = {
    "p1-lexer": ["按字符的特点来区分", "先列常见的词再去对照"],
    "p1-parser": ["看各部分能不能按规则组合", "先用几个小例子来判断"],
    "p1-ast": ["先看清各部分的层次", "先按文字顺序逐步分析"],
    "p2-symbols": ["把变量信息集中记下来", "用到变量时再回头去找"],
    "p2-semantics": ["先说清哪些用法不合理", "先试一段容易出错的程序"],
    "p2-interpreter": ["按程序的顺序一步步算", "先拆开看每一小步的结果"],
    "p3-ir": ["先把处理过程拆成小步骤", "先统一后面要用的形式"],
    "p4-registers": ["先安排好每个结果放哪里", "先保证需要时还能找得到"],
    "p4-target": ["先照着前面的结果逐步转换", "先用最简单的程序打通流程"],
}

GAP_CHOICES = {
    "p1-lexer": ["先看不认识的字符是什么", "先看它前后的词是否分清"],
    "p1-parser": ["先看提示停在什么位置", "先看括号的配对关系"],
    "p1-ast": ["先看树中各部分的层次", "先看运算之间的先后关系"],
    "p1-language": ["先说清允许哪些写法", "先说清每种写法的含义"],
    "p2-symbols": ["先查先前保存的变量信息", "先确认当前用的是哪个变量"],
    "p2-semantics": ["先检查名字是否已经定义", "先检查这种用法是否合理"],
    "p2-interpreter": ["先核对各步算出的值", "先核对两步计算的顺序"],
    "p2-error-coverage": ["先区分不同的出错原因", "先看提示能否说明问题"],
    "p3-ir": ["对照前后表达的意思", "检查各步之间的衔接"],
    "p4-registers": ["看结果以后是否还要用", "看结果会不会被提前覆盖"],
    "p4-target": ["核对最终运行结果", "沿处理过程检查含义"],
}

TOPIC_CONTEXT = {
    "p1-lexer": "编译器刚读进一段程序时，看到的是一串字符。",
    "p1-parser": "认出每个词以后，编译器还要检查它们能不能按规则组成一句程序。",
    "p1-ast": "一个算式里可能同时有加法、乘法和括号。",
    "p1-language": "写程序的人需要知道这门语言允许哪些写法。",
    "p2-symbols": "在一段程序里，同一个变量名可能会出现好几次。",
    "p2-semantics": "有些程序看起来写得通顺，里面的变量却可能用错了。",
    "p2-interpreter": "一条计算语句可能要分好几步才能得到结果。",
    "p2-error-coverage": "程序写错时，使用者需要知道哪里出了问题。",
    "p3-ir": "从读懂原程序到生成最终代码，编译器中间还有一步转换。",
    "p4-registers": "程序计算到一半时，有些结果要留给后面的步骤。",
    "p4-target": "编译的最后一步要生成可以在目标环境运行的内容。",
}


def contextualize_method_question(task_id: str, focus: str, question: str) -> str:
    """Give a short spoken question a clear setting without changing its ask."""
    if len(question) >= 36 or "。" in question:
        return question
    setting = TOPIC_CONTEXT.get(task_id, "先回想你提交的材料中已经完成的那部分。")
    if task_id == "p3-ir" and focus == "gap":
        setting = "程序转换成中间记录后，写法变了，但它做的事情应该一样。"
    return setting + question


def method_candidate(context: dict, focus: str, *, choice: bool, seed: int) -> dict:
    from backend.app.services.compiler_questions import make_choices
    design, gap, goal, concept, options = BANK.get(context["task_id"], DEFAULT)
    if focus == "theory":
        cues = [(concept, *options), ("想知道自己懂没懂，先试哪一种办法？", "换个小例子自己解释一遍", "照着原来的说法再念一遍")]
        question = concept if choice else concept + "用自己的话说说就好。"
    elif focus == "design":
        cues = [(design, *METHOD_CHOICES.get(context["task_id"], ["先理清要解决什么问题", "先看各步如何衔接"])),
                ("一个办法适不适合，先看什么？", "能不能解决自己的问题", "名字听起来复不复杂")]
        question = design
    else:
        cues = [(gap, *GAP_CHOICES.get(context["task_id"], ["先看要处理的内容", "先看各步之间的关系"])),
                (concept, *options)]
        question = gap
    choices = make_choices(cues, seed)
    if choice:
        question = choices[0]["question"]
    question = contextualize_method_question(context["task_id"], focus, question)
    return dict(task_id=context["task_id"], focus={"design":"说说采用的方法", "gap":"找一找还不懂的地方", "theory":"聊一个基本道理"}[focus],
        interview_focus=focus, learning_goal=goal, question=question, question_type="choice" if choice else "open",
        options=choices[0]["options"] if choice else [],
        choice_evaluation="knowledge" if focus == "theory" else "reasoning",
        correct_option=choices[0]["correct_option"] if choice and focus == "theory" else None,
        guidance_choices=choices, report_context=context, evidence_hint="；".join(context["source_refs"]),
        sufficient_answer_criteria=["用自己的话说清采用的办法或一个基本道理，不要求背代码和工具用法",
            "从实际回答找出卡住的地方；材料缺项不直接等于知识薄弱，提示后能复述不等于已经独立掌握"])


def refresh_saved_guidance(analysis: dict) -> dict:
    """Clarify short prompts and replace generic cues using the saved facts."""
    from copy import deepcopy
    from backend.app.services.assessment import render_choice
    generic = re.compile(r"先试一个很小的例子|换个更简单的例子|先用一个小例子试试看")
    result = analysis
    for index, q in enumerate(analysis.get("question_plan", [])):
        if not q.get("report_context") or q.get("interview_focus") not in {"design", "gap", "theory"}:
            continue
        wording = contextualize_method_question(q.get("task_id", ""), q["interview_focus"], q["question"])
        has_generic_cue = bool(generic.search(json.dumps(q.get("guidance_choices", []), ensure_ascii=False) + "".join(q.get("options", []))))
        if wording == q["question"] and not has_generic_cue:
            continue
        if result is analysis:
            result = deepcopy(analysis)
        updated = result["question_plan"][index]
        updated["question"] = wording
        if not has_generic_cue:
            continue
        candidate = method_candidate(q["report_context"], q["interview_focus"], choice=q.get("question_type") == "choice", seed=0)
        updated["guidance_choices"] = candidate["guidance_choices"]
        updated["follow_up_when_insufficient"] = [render_choice(c) for c in candidate["guidance_choices"]]
        if any(generic.search(option) for option in q.get("options", [])):
            updated["options"] = candidate["options"]
    return result
