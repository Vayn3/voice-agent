"""Generate a searchable Chinese sample report from actual scanner test evidence."""
from pathlib import Path
import json
import zipfile
from xml.sax.saxutils import escape

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, PageBreak, Table, TableStyle, Preformatted

ROOT = Path(__file__).resolve().parents[1]
SAMPLE = ROOT / "examples/compiler-lab1"
OUT = ROOT / "output/pdf"
OUT.mkdir(parents=True, exist_ok=True)
evidence = json.loads((SAMPLE / "run-results.json").read_text())
assert evidence["passed"] and all(case["passed"] for case in evidence["cases"])
catalog = json.loads((ROOT / "data/courses/compiler-2026.json").read_text())
font = Path("/System/Library/Fonts/Supplemental/Arial Unicode.ttf")
if not font.exists():
    raise RuntimeError("Set a Chinese TrueType font path in generate_compiler_sample.py for this platform.")
pdfmetrics.registerFont(TTFont("Chinese", str(font)))
ink = colors.HexColor("#203249")
blue = colors.HexColor("#2864A0")
styles = {
    "body": ParagraphStyle("body", fontName="Chinese", fontSize=10.5, leading=17, textColor=ink, spaceAfter=9, wordWrap="CJK"),
    "title": ParagraphStyle("title", fontName="Chinese", fontSize=25, leading=37, textColor=ink, alignment=TA_CENTER, spaceAfter=18, wordWrap="CJK"),
    "h1": ParagraphStyle("h1", fontName="Chinese", fontSize=17, leading=26, textColor=blue, spaceAfter=16, wordWrap="CJK"),
    "h2": ParagraphStyle("h2", fontName="Chinese", fontSize=12, leading=20, textColor=blue, spaceBefore=8, spaceAfter=8, wordWrap="CJK"),
    "small": ParagraphStyle("small", fontName="Chinese", fontSize=9, leading=14, textColor=ink, wordWrap="CJK"),
    "code": ParagraphStyle("code", fontName="Courier", fontSize=9, leading=12, spaceAfter=10),
}
story = []
def p(text, kind="body"):
    story.append(Paragraph(escape(text).replace("\n", "<br/>"), styles[kind]))
def table(rows, widths):
    data = [[Paragraph(escape(str(cell)), styles["small"]) for cell in row] for row in rows]
    t = Table(data, colWidths=widths, hAlign="LEFT")
    t.setStyle(TableStyle([
        ("BACKGROUND", (0,0), (-1,0), colors.HexColor("#EAF1F8")),
        ("GRID", (0,0), (-1,-1), .4, colors.HexColor("#CCD8E5")),
        ("VALIGN", (0,0), (-1,-1), "TOP"),
        ("LEFTPADDING", (0,0), (-1,-1), 8), ("RIGHTPADDING", (0,0), (-1,-1), 8),
        ("TOPPADDING", (0,0), (-1,-1), 7), ("BOTTOMPADDING", (0,0), (-1,-1), 7),
    ]))
    story.append(t)
    story.append(Spacer(1, 10))
def newpage():
    story.append(PageBreak())

story.append(Spacer(1, 30 * mm))
p("编译技术实验及课程设计\n简单示例报告", "title")
p("实验一：Flex与手工自动机词法分析", "title")
table([
    ["项目", "信息"], ["课程 / 任课教师", "编译技术实验 / 胡雯蔷"],
    ["课程码 / 提交阶段", "COMP2026 / lab1（实验1）"],
    ["报告身份", "系统验收样例（非学生作业、非正式成绩）"],
    ["依据", "test2 分支课程任务书与 compiler-2026.json"],
    ["日期", "2026年10月14日"],
], [48 * mm, 120 * mm])
p("本报告用于测试PDF解析、课程任务映射、源码联合审查、语音提问和总结链路。示例仅实现实验一，不声称完成整门课程。当前封面与目录为演示格式，教师统一模板未随任务书提供。", "small")
newpage()

p("目录与完成范围", "h1")
table([["内容", "页码"], ["目录、任务对应和证据边界", "2"], ["语言范围与两种实现", "3"], ["构建过程与实际测试", "4"], ["语音答辩参考与反思", "5"]], [140*mm, 28*mm])
p("1. 任务对应", "h2")
table([
    ["任务 / 阶段", "本示例状态"],
    ["lab1-flex：lex.l生成词法分析器", "已编写、编译并通过本报告中的测试"],
    ["lab1-automaton：手工C/C++自动机", "独立C实现；已编译并通过相同测试"],
    ["实验2：语法分析、AST显示", "未实现，未提交 parser.y/displayAST.c"],
    ["实验3：符号表与解释执行", "未实现；未声称验证 3/2 或 3.0/2"],
    ["课设阶段一至四", "未实现完整语言、15种语义错误、IR、寄存器分配与目标代码"],
], [81*mm, 87*mm])
p("任务书允许AI辅助，要求说明完成范围并提供源码、测试与报告。本样例不含头歌通关记录、统一封面模板或课堂现场检查证明。全课程提交还需补足未实现阶段及正式交付材料。")
p("2. 证据边界", "h2")
p("本机执行证据由 test_scanners.py 生成，并保存在 run-results.json。平台对上传程序做静态审查，不会执行学生代码。只上传PDF时，模型看到的是报告描述；与源码ZIP联合提交才能进一步核对实现。")
newpage()

p("语言范围与两种实现", "h1")
p("3. 单词定义", "h2")
table([
    ["二元组类别", "规则 / 示例"],
    ["KW", "if、else、while、for、int、float、char、return"],
    ["ID", "ASCII字母或下划线开头，后接字母、数字或下划线"],
    ["INT", "连续十进制数字；如12"],
    ["OP", "+ - * / = < > !，以及 <= >= == != ++ -- += -="],
    ["SEP / ERROR", "括号、花括号、分号、逗号、方括号 / 其他错误字符"],
], [39*mm, 129*mm])
p("float与char只作为关键字识别，不代表实现了浮点或字符语义。此处的整数扫描也不执行数值转换或范围检查。")
p("4. Flex实现（lex.l 第6至13行）", "h2")
p("关键字规则放在标识符规则前。Flex先取最长匹配；长度相同时优先较早规则。因此if识别为KW，ifx整体识别为ID。多字符运算符整体输出，空白忽略，兜底规则输出(ERROR,字符)后继续扫描。")
p("5. 手工自动机（manual.c）", "h2")
p("START按首字符进入IDENTIFIER或INTEGER状态，循环读取同类后续字符；读到边界时用ungetc回退一个字符。标识符扫描结束后查关键字表。运算符用一次前瞻识别两字符形式。错误字符输出后回到START，EOF终止。")
p("手工token缓冲区256字节，最多保存255字节；过长时消费完整单词，输出token-too-long并恢复。Flex版本没有相同长度限制，这是两个实现的已知差异。")
p("限制：不解析小数、字符串、注释、多字节标识符，不构造AST、符号表或目标代码。", "small")
newpage()

p("构建过程与实际测试", "h1")
p("6. 复现方式", "h2")
story.append(Preformatted("python examples/compiler-lab1/test_scanners.py\n# flex -> lex.yy.c -> clang -> flex-lexer\n# clang -std=c11 -Wall -Wextra -Werror manual.c", styles["code"]))
p(f"执行环境：{evidence['platform']}。生成代码、可执行程序在本机build目录；联合提交ZIP包含源码、测试脚本和运行证据，未包含二进制。", "small")
p("7. 实际测试结果", "h2")
table([
    ["输入 / 检查点", "结果"],
    ["if ifx _a a1 12 @", "KW、ID、ID、ID、INT、ERROR；两版本一致"],
    ["a<=12; b++;", "<=及++整体识别；两版本一致"],
    ["@if（无末尾换行）", "先报错误字符，再识别if；两版本一致"],
    ["仅空格、换行、制表符", "输出为空；两版本一致"],
    ["int a=12; if(a>=3){a-=1;}", "关键字、括号、>=、-=均符合期望；两版本一致"],
    ["300个x之后接 if（手工版本）", "先报token-too-long，再识别if；通过"],
], [85*mm, 83*mm])
p("第一组的真实输出：", "small")
story.append(Preformatted(evidence["cases"][0]["outputs"]["flex-lexer"].rstrip(), styles["code"]))
p("测试统计：五组输入各运行两个扫描器，共十次输出断言通过；另有一次手工溢出恢复断言通过。上述结果只证明列出的输入通过，不证明所有边界正确或完整编译器已完成。", "small")
newpage()

p("语音答辩参考与反思", "h1")
p("以下内容是非学生样例的参考回答，用于验收提问与记录，不是实际学生口述。", "small")
p("8. 实现理解", "h2")
p("问：关键字与标识符的匹配有何区别？\n答：Flex先选最长匹配，等长再按规则顺序。if匹配KW；ifx更长，整体匹配ID。手工版本先读完整标识符，再查关键字表。")
p("问：手工自动机如何处理边界与错误？\n答：标识符和整数分别在独立状态中延续；读到第一个不属于单词的字符就回退，下一轮重新处理。@输出错误二元组后继续，所以@后面的if仍能被识别。长单词消费完再报错，避免把一个长单词拆成多个合法ID。")
p("9. 学习收获与AI体验", "h2")
p("学习收获：理解了最长匹配与规则优先级并非同一件事，也看到了正则规则与手工状态转移的对应。下一步需要学习如何将token连接到语法产生式与AST。")
p("AI辅助：使用AI辅助组织规则、测试和报告；通过本机编译及实际输出核验这些材料。生成的内容仍需要人工审查；这里明确承认浮点、注释和后续阶段尚未实现。")
p("10. 课程感受与建议", "h2")
p("课程感受：把自动机理论转成可观察的单词输出有助于理解编译前端。手工回退与EOF处理容易出错，需要边界测试。课程建议：增加关键字边界、错误恢复和长单词处理的演示，并提供从token到AST的连续案例。")
p("11. 参考与后续工作", "h2")
p("依据：仓库 docs/compiler-taskbook-transcription.txt、data/courses/compiler-2026.json，以及本样例lex.l/manual.c/test_scanners.py/run-results.json。下一步补语法分析、AST、解释执行与课程设计四阶段，再按正式模板与头歌要求完整提交。", "small")

def footer(canvas, doc):
    canvas.setStrokeColor(colors.HexColor("#CCD8E5"))
    canvas.line(21*mm, 17*mm, 189*mm, 17*mm)
    canvas.setFont("Chinese", 8)
    canvas.setFillColor(ink)
    canvas.drawString(21*mm, 12*mm, "COMP2026 | 实验一系统验收样例 | 非正式学生成绩")
    canvas.drawRightString(189*mm, 12*mm, str(doc.page))

pdf = OUT / "compiler-lab1-sample-report.pdf"
SimpleDocTemplate(str(pdf), pagesize=A4, rightMargin=21*mm, leftMargin=21*mm,
                  topMargin=22*mm, bottomMargin=25*mm,
                  title="编译技术实验一简单示例报告", author="系统验收样例").build(story, onFirstPage=footer, onLaterPages=footer)
archive = OUT / "compiler-lab1-submission.zip"
with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED) as z:
    for name in ["lex.l", "manual.c", "test_scanners.py", "README.md", "run-results.json"]:
        z.write(SAMPLE / name, f"compiler-lab1/{name}")
print(pdf)
print(archive)
