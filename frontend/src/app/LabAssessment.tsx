import type { AnalysisResult, CourseSummary } from "@/types/api";

export function CourseRequirements({ course }: { course: CourseSummary }) {
  return <div className="lab-requirements">
    <p><strong>任课教师：</strong>{course.teacher_name || "未填写"}</p>
    {course.assignment_spec?.evaluation_mode === "compiler_progress" && <>
      <p>一次提交当前项目版本，自动识别四个阶段的进度。实验1、2归阶段一，实验3归阶段二，阶段三、四相当于实验4、5。</p>
      <p>基本实现阶段三以90分、阶段四以95分为作业基准，再结合理论掌握、自己作业与方法的熟悉度和AI验证反思调整。未完成的后续阶段不平均扣分。</p>
      <p>每轮先从课件题库随机抽1道简单课堂题，再聊已确认完成的阶段，每阶段1个作业主问题。完成前两阶段共2道作业题，完成四阶段共4道，另加课堂题1道。用白话聊采用的方法，少问代码，重点发现还不懂的地方。讲清楚就换题，需要帮助时最多延伸2轮，AI反思融入末题。答题停顿等待约4秒，说“让我想一下”可继续思考。</p>
    </>}
    {course.assignment_spec?.stages?.map((stage) => <details key={stage.id}>
      <summary>{stage.name}</summary>
      {stage.tasks.map((task) => <div className="brief-item" key={task.id}>
        <strong>{task.title} · {task.optional ? "选做" : "必做"}</strong><p>{task.requirement}</p>
      </div>)}
    </details>)}
    <details open={!course.assignment_spec?.stages?.length}>
      <summary>完整任务书与提交、答辩、评分要求</summary>
      <p className="qa-summary">{course.assignment_requirements}</p>
    </details>
  </div>;
}

const statuses: Record<string, string> = { met: "满足", partial: "部分满足", missing: "未完成", insufficient_evidence: "证据不足" };

export function LabAssessment({ result }: { result: AnalysisResult | null | undefined }) {
  if (!result) return null;
  return <div className="lab-assessment">
    {result.stage_assessments?.length ? <>
      <h3>实验完成度与实现分析</h3>
      {result.stage_progress ? <>
        <p><strong>识别进度：{result.stage_progress.stage_name}</strong> · 作业基准 {result.stage_progress.baseline_score}/100</p>
        <p className="hint">{result.stage_progress.note} 最终建议分结合理论、自己作业与方法的熟悉度和AI反思。</p>
      </> : <p className="hint">评价范围：{result.scoring_scope} · 必做任务粗略完成度：{result.preliminary_assignment_score ?? "待核实"}/100。最终评分结合语音答辩表现。</p>}
      {result.stage_assessments.map((stage) => <details key={stage.stage_id} open={!result.stage_progress || stage.tasks.some(task => task.status === "met" || task.status === "partial")}>
        <summary>{stage.stage_name} · {stage.completion_score}/100</summary>
        <p>{stage.conclusion}</p>
        {stage.tasks.map((task) => <article className="brief-item" key={task.task_id}>
          <strong>{task.title}（{task.optional ? "选做" : "必做"}） · {statuses[task.status] || task.status} · {task.score}/100</strong>
          <p>{task.implementation_details}</p>
          <p><strong>证据：</strong>{task.evidence.join("；") || "未找到可核实证据"}</p>
          <p><strong>优点：</strong>{task.strengths.join("；") || "暂无明确证据"}</p>
          <p><strong>不足：</strong>{task.weaknesses.join("；") || "暂无明确不足"}</p>
        </article>)}
      </details>)}
    </> : null}
    {result.teacher_attention?.length ? <div className="brief-item"><strong>待核实与关注点</strong><ul>{result.teacher_attention.map((item, i) => <li key={i}>{item}</li>)}</ul></div> : null}
    {result.legacy_evaluation?.result?.final_assessment && <details>
      <summary>历史评分（旧版规则，原记录保留）</summary>
      <p>原建议分：{result.legacy_evaluation.result.final_assessment.final_score ?? "尚未完成"}；当前版本使用四阶段进度与有限答辩重新评价。</p>
    </details>}
    {result.previous_interviews?.length ? <details>
      <summary>此前答辩评分（{result.previous_interviews.length}次，原记录保留）</summary>
      {result.previous_interviews.map((item, index) => <div className="brief-item" key={index}>
        <strong>第{index + 1}次：{item.final_assessment?.final_score ?? "待复核"}分</strong>
        {item.voice_qa_summary && <p>{item.voice_qa_summary}</p>}
      </div>)}
    </details> : null}
    {result.file_coverage?.length ? <details><summary>文件审查覆盖情况（{result.file_coverage.filter(f => f.status === "reviewed").length}份已审查）</summary>
      <ul>{result.file_coverage.map((file, i) => <li key={i}>{file.name}：{file.status === "reviewed" ? `已审查 · ${file.chunks}块` : file.reason || "未分析"}</li>)}</ul>
      <p className="hint">源码全部分块静态阅读，未执行程序；PDF/Word使用文档模型解析，提取质量需结合证据核实。</p>
    </details> : null}
  </div>;
}

export function FinalScore({ result }: { result: AnalysisResult | null | undefined }) {
  const assessment = result?.final_assessment;
  if (!assessment) return null;
  const components = [["作业质量", assessment.assignment], ["实现理解与答辩", assessment.oral_defense], ["学习反思", assessment.reflection]] as const;
  const progressMode = assessment.grading_mode === "milestone_adjustment";
  const adjustments = [["理论掌握", assessment.theory], ["自己作业与报告熟悉度", assessment.code_familiarity], ["AI验证与反思", assessment.reflection]] as const;
  return <div className="final-assessment">
    <h3>{assessment.final_score === null ? "答辩证据不足，待教师复核" : `最终建议评分：${assessment.final_score} / 100`}</h3>
    <p>评分范围：{assessment.scoring_scope}</p>
    <p>作业熟悉度：{assessment.familiarity} · {assessment.familiarity_rationale}</p>
    {progressMode && <p>作业进度基准：{assessment.assignment.score}分 · {assessment.stage_progress?.stage_name}</p>}
    {assessment.assistance_summary && <p className="hint">
      无答案提示的自主回答 {assessment.assistance_summary.independent_main_answers} 次 ·
      提示后回答 {assessment.assistance_summary.guidance_answers} 次 ·
      选择正确 {assessment.assistance_summary.correct_choices} 次；提示后的作答会单独评价。
    </p>}
    {progressMode ? adjustments.map(([name, component]) => component && <div className="brief-item" key={name}>
      <strong>{component.score === null || component.assessment_status === "not_assessed" ? `${name}：未考察` :
        `${name}：${component.score}/100 · 基准调整 ${(component.adjustment ?? 0) > 0 ? "+" : ""}${component.adjustment ?? 0}分`}</strong>
      <p>{component.rationale}</p>{component.evidence.length > 0 && <p className="hint">依据：{component.evidence.join("；")}</p>}
    </div>) : components.map(([name, component]) => <div className="brief-item" key={name}>
      <strong>{name}：{component.score}/100 · 权重{component.weight}% · 折合{component.weighted_points}分</strong>
      <p>{component.rationale}</p><p className="hint">依据：{component.evidence.join("；")}</p>
    </div>)}
    {assessment.missing_required_questions?.length ? <p className="message">待补充必答问题：{assessment.missing_required_questions.join("、")}</p> : null}
    <p><strong>优点：</strong>{assessment.strengths.join("；")}</p>
    <p><strong>不足：</strong>{assessment.weaknesses.join("；")}</p>
    <p><strong>改进建议：</strong>{assessment.improvements.join("；")}</p>
    <p className="hint">{assessment.grading_note}</p>
  </div>;
}
