"""Build the four-stage compiler course from the taskbook and teacher policy."""
import hashlib
import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def task(id, title, requirement, *, core=False, optional=False, legacy_ids=()):
    return dict(id=id, title=title, requirement=requirement, core=core, optional=optional, legacy_ids=list(legacy_ids))


def stage(id, name, labs, tasks, focus):
    return dict(id=id, name=name, includes_labs=labs, tasks=tasks, oral_focus=focus)


STAGES = [
    stage('phase1', '阶段一：词法分析与语法分析（实验1、2）', ['实验1', '实验2'], [
        task('p1-lexer', '词法分析', '识别记号、区分关键字与标识符，处理错误字符并展示记号序列。可使用Flex、ANTLR或手工自动机；基础实验1的两种实现作为同阶段训练证据，不重复评分，也不强制完整编译器同时保留两套词法器。', core=True, legacy_ids=['lab1-flex','lab1-automaton','design1-parser']),
        task('p1-parser', '语法分析与词法协作', '实现文法、token和语义值衔接、优先级与结合性及语法错误处理。检查实际解析代码和测试，不限定parser.y文件名或工具。', core=True, legacy_ids=['lab2-parser','design1-parser']),
        task('p1-ast', 'AST构造与可视化', '用产生式动作或等价实现构造、连接并展示抽象语法树；调试展示可开关。', core=True, legacy_ids=['lab2-ast','design1-parser']),
        task('p1-language', '语言定义与功能范围', '为自定义语言命名并给出文法。完整要求包括char/int/float，算术、比较、自增自减、复合赋值，if/while/break/continue/for、多维数组、行注释与块注释。逐项记录支持范围与不足，不要求预处理、多文件；不能把尚未完成阶段当成已完成。', legacy_ids=['design1-language']),
        task('p1-extensions', '选做语言扩展', '字符串、switch、结构为选做。未完成不扣必做分。', optional=True, legacy_ids=['design1-extensions']),
    ], ['结合自己的词法规则解释一次记号识别及错误处理', '说明自己的文法和AST节点如何对应具体输入']),
    stage('phase2', '阶段二：符号表、语义分析与解释执行（实验3）', ['实验3'], [
        task('p2-symbols', '符号表设计与管理', '符号表记录名称、类型和值或相关属性，解释插入、查找、更新及调试展示。基础实验允许单作用域，不能擅自要求多作用域。', core=True, legacy_ids=['lab3-symbols','design2-symbols']),
        task('p2-semantics', '属性计算与语义检查', '沿AST或等价结构进行类型/属性计算，检查未定义变量等静态语义错误，引用检测逻辑与触发样例。检查基础语义链路而非只统计文字清单。', core=True, legacy_ids=['lab3-undefined','design2-errors']),
        task('p2-interpreter', '解释执行与类型处理', '检查赋值/输入的类型和值更新，整型与浮点混合转换，3/2=1、3.0/2=1.500000等边界；如采用编译执行路线，注明替代实现与测试，不将未实现的解释器写成已完成。', legacy_ids=['lab3-input','lab3-arithmetic']),
        task('p2-error-coverage', '语义错误覆盖深度', '任务书原文最低要求15种以上静态语义错误。保留该完整要求，按不同类别及独立样例核对，未达数量明确为不足；基本完成阶段的判断基于符号表与语义核心链路，不因少量边界遗漏否认已实现的后续阶段。', legacy_ids=['design2-errors']),
    ], ['选择自己的符号表操作说明一次查找或更新', '结合一条实际错误解释类型规则、诊断位置和测试']),
    stage('phase3', '阶段三：中间代码生成（相当于实验4）', ['实验4'], [
        task('p3-ir', 'IR定义与生成', '定义中间代码形式并从前端/语义结果生成IR，能解释表达式、临时变量、控制流等实际支持范围，展示可开关。仅写死示例输出不算实现。允许LLVM等工具；后续支持限制须说明。', core=True, legacy_ids=['design3-ir']),
        task('p3-optimization', '选做代码优化', '基本块、DAG等优化为选做；未完成不扣必做分，实现时核对优化前后语义一致性。', optional=True, legacy_ids=['design3-optimization']),
    ], ['追踪自己的一段表达式或控制流如何变成IR并说明原因']),
    stage('phase4', '阶段四：目标代码生成（相当于实验5）', ['实验5'], [
        task('p4-registers', '寄存器或目标存储分配', '说明寄存器分配、临时变量映射及不足时的处理；使用LLVM等工具时解释采用的配置和分配机制，不因借助工具扣分。', core=True, legacy_ids=['design4-registers']),
        task('p4-target', '目标代码生成与验证', '选定目标语言并由IR生成目标代码，提供构建、运行或对照测试证据。MIPS/QTSPIM/MARS为建议，LLVM等路线允许。可明确限制为整型等范围。静态审查不等于平台已执行验证。', core=True, legacy_ids=['design4-target']),
    ], ['追踪自己的IR到目标指令及寄存器/存储位置，并解释验证方法']),
]

POLICY = '''

四、教师补充的本系统评价口径
1. 一次提交当前版本的完整项目材料，系统识别四阶段进度，不再按实验1/2/3与课设重复拆分提交。实验1、2归阶段一，实验3归阶段二，阶段三、四相当于实验4、5。提交历史独立保留。
2. 每阶段核心任务有源码等证据、完成度至少60分时视为基本实现；阶段按编译链路连续确认。完整功能和边界缺项仍逐项展示；未完成后续阶段不参与已完成部分的平均扣分。仅报告声明或写死输出不能认定实现。
3. 作业基准：阶段一70、阶段二80、阶段三90、阶段四95；前三者上限分别79、89、94，阶段四最高100。尚未基本完成阶段一时，按已有核心证据给0到69分。阶段一、二分值是本次系统设置的默认基准。
4. 最终分以作业进度基准为起点，按理论掌握、自己代码熟悉度和AI使用反思调整：基准+0.20×(理论分−80)+0.25×(代码熟悉分−80)+0.05×(AI反思分−80)，限制在相应阶段上限和0到100内。代码熟悉分不足40时最高69。80表示基本掌握；不因使用AI本身、口音或课程负面反馈扣分。AI反思看验证、修改和局限意识，不能靠“用了/没用AI”直接加减分。
5. 答辩围绕该学生报告/作业，每阶段四道题讨论有证据的亮点、自己的设计取舍、不足待核实和改进反思，另有一道相关基本原理题；最后结合具体设计交流AI辅助分工、验证与独立判断。每阶段5至6个主问题，选择题与具体开放题约各半，每题后交流2至3轮，不要求背诵函数名、行号或过细实现。报告声明但缺源码/运行证据的设计允许口头核实，不据此认定实现；材料未提到或明确未实现的阶段不强制考察。主问题单独计数，不再采用合计十问的限制。
6. 每个主问题后围绕学生实际回答继续2至3轮循循善诱的互动。先回应具体理解，再用小例子、反例、类比或线索帮助发现问题，不因为回答较长就机械说“好的”换题；每轮说两三句并等待回应，不强制选择题。不会时换说法，必要时才给选项。每题最多3轮延伸，要求跳过时提前收束，延伸不计主问题。区分无答案提示的自主解释、获得线索后的回想与复述已教答案，不凭不会或AI使用推断代写。
7. 未实际问到的评分维度标记未考察，不以其他问题的表现推断AI反思，不凑问答引用、不给零分或假定掌握。必答或评分证据不足时只给阶段总结，不生成最终分。评分是供教师复核的建议，静态审查不宣称已经运行。头歌提交、报告格式与原任务书的完整功能要求继续保留，选做未实现不扣必做分。
'''


def build():
    source = ROOT / 'docs/compiler-taskbook-transcription.txt'
    original = source.read_text(encoding='utf-8')
    spec = dict(version=2, evaluation_mode='compiler_progress', source=str(source.relative_to(ROOT)),
                source_sha256=hashlib.sha256(source.read_bytes()).hexdigest(), stages=STAGES,
                grading_origin='任务书四阶段要求及教师2026-10-19追加评价口径，供教师复核',
                grading=dict(mode='milestone_adjustment', basic_threshold=60, anchors=[70,80,90,95],
                             ceilings=[69,79,89,94,100], reference_score=80, theory_factor=.20,
                             code_familiarity_factor=.25, ai_reflection_factor=.05, low_familiarity_threshold=40,
                             low_familiarity_ceiling=69),
                interview=dict(main_questions_per_stage_min=5, main_questions_per_stage_max=6,
                    max_main_questions=24, max_follow_ups_per_question=3, follow_ups_count_as_main=False,
                    min_dialogue_rounds=2, max_dialogue_rounds=3, feedback_mode='answer_conditioned',
                    max_total_turns=96, control_mode='adaptive_tts', plan_version=6, question_style='report_centered_socratic',
                    choice_main_ratio=.5, report_questions_per_stage=4, theory_questions_per_stage=1,
                    report_claims_are_not_verified_implementation=True),
                submission_mode='auto_detect', semantic_error_minimum=15,
                global_requirements=['一次提交完整当前版本，自动识别四个编译阶段，不重复计算基础实验',
                    '保留源码、构建说明、测试和报告证据，后续阶段的合理限制须说明',
                    '遵守原任务书报告格式与头歌提交要求', 'AI辅助和其他工具允许，重点核实学生对理论和自己代码的理解'])
    catalog = dict(id='COMP2026', name='编译技术实验', teacher_name='胡雯蔷', owner_username='teacher',
                   assignment_name='四阶段编译器实现与语音答辩', assignment_requirements=original+POLICY, assignment_spec=spec)
    target=ROOT/'data/courses/compiler-2026.json'
    target.write_text(json.dumps(catalog,ensure_ascii=False,indent=2)+'\n')
    print(target)


if __name__ == '__main__':
    build()
