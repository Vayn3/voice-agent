"use client";

import Link from "next/link";
import { useEffect, useState } from "react";
import { FinalScore, LabAssessment } from "@/app/LabAssessment";
import { VoiceQAConsole } from "@/app/student/VoiceQAConsole";
import { createVoiceQASummary, getSession, listInterviews, retryAnalysis } from "@/lib/api";
import type { AnalysisResponse, SessionSummary, VoiceMessage } from "@/types/api";
import { EvaluationArchive } from "./EvaluationArchive";

const EMPTY_MESSAGES: VoiceMessage[] = [];
const roundStates: Record<string, string> = { ready: "未开始", running: "问答中", finished: "已结束", interrupted: "已中断，记录保留" };

export function EvaluationWorkspace({ analysisId, showStudentCourses = false }: { analysisId: string; showStudentCourses?: boolean }) {
  const [analysis, setAnalysis] = useState<AnalysisResponse | null>(null);
  const [currentRound, setCurrentRound] = useState<AnalysisResponse | null>(null);
  const [rounds, setRounds] = useState<SessionSummary[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [consoleKey, setConsoleKey] = useState("new");
  const [busy, setBusy] = useState(false);
  const [grading, setGrading] = useState(false);
  const [loadingRound, setLoadingRound] = useState(false);
  const [message, setMessage] = useState("");

  useEffect(() => {
    let cancelled = false;
    (async () => {
      const requested = await getSession(analysisId);
      const root = requested.session.source_analysis_id ? await getSession(requested.session.source_analysis_id) : requested;
      const saved = await listInterviews(root.session.id);
      if (cancelled) return;
      setAnalysis(root); setRounds(saved);
      if (requested.session.source_analysis_id) { setCurrentRound(requested); setSelectedId(requested.session.id); setConsoleKey(requested.session.id); }
    })().catch(error => { if (!cancelled) setMessage(error.message); });
    return () => { cancelled = true; };
  }, [analysisId]);
  useEffect(() => {
    if (!analysis || !["pending", "processing"].includes(analysis.session.status)) return;
    const timer = window.setInterval(() => getSession(analysis.session.id).then(setAnalysis).catch(error => setMessage(error.message)), 2500);
    return () => window.clearInterval(timer);
  }, [analysis?.session.id, analysis?.session.status]);
  useEffect(() => {
    if (busy || !currentRound || !["ready", "running"].includes(currentRound.session.round_state || "")) return;
    const timer = window.setInterval(() => getSession(currentRound.session.id).then(setCurrentRound).catch(error => setMessage(error.message)), 2500);
    return () => window.clearInterval(timer);
  }, [busy, currentRound?.session.id, currentRound?.session.round_state]);

  async function refreshRound(roundId?: string) {
    const id = roundId || currentRound?.session.id;
    if (id) {
      setCurrentRound(await getSession(id)); setSelectedId(id);
    }
    if (analysis) setRounds(await listInterviews(analysis.session.id));
  }
  async function selectRound(id: string) {
    if (busy || grading || loadingRound) return;
    setMessage("");
    setLoadingRound(true);
    try {
      setCurrentRound(id ? await getSession(id) : null);
      setSelectedId(id); setConsoleKey(id || `new-${Date.now()}`);
    } catch (error) { setMessage(error instanceof Error ? error.message : "无法读取该轮记录"); }
    finally { setLoadingRound(false); }
  }
  async function retrySummary() {
    if (!currentRound) return;
    setGrading(true); setMessage("");
    try { await createVoiceQASummary(currentRound.session.id); await refreshRound(); }
    catch (error) { setMessage(error instanceof Error ? error.message : "生成总结失败"); await refreshRound(); }
    finally { setGrading(false); }
  }

  return <section className="workspace evaluation-detail">
    <div className="page-head"><div><p className="eyebrow">已保存分析 · 独立语音问答</p><h1>{analysis ? `${analysis.session.student_name} 的实验评价` : "加载学生评价…"}</h1></div><div className="voice-actions">{showStudentCourses && <Link className="secondary-button" href="/student">返回我的课程</Link>}<Link className="secondary-button" href="/evaluations">返回分析库</Link></div></div>
    {message && <p className="message error" role="status">{message}</p>}
    {analysis && <>
      <p className="hint">{analysis.session.student_number && <>学号 {analysis.session.student_number} · </>}{analysis.session.course_name} · 分析 {analysis.session.id.slice(0, 8)}</p>
      {analysis.session.status !== "completed" ? <>
        <p className="message">{analysis.session.status === "failed" ? `分析失败：${analysis.session.error}` : "材料已保存，正在排队或分析。完成后可直接开始问答。"}</p>
        {analysis.session.analysis_progress && <p className="hint">已审查 {analysis.session.analysis_progress.completed_files ?? 0}/{analysis.session.analysis_progress.total_files} 个文件 · 已用时 {analysis.session.analysis_progress.elapsed_seconds} 秒</p>}
        {analysis.session.status === "failed" && <button type="button" className="primary-button" onClick={() => retryAnalysis(analysis.session.id).then(setAnalysis).catch(error => setMessage(error.message))}>重试作业分析</button>}
        <EvaluationArchive session={analysis.session} onChange={async () => setAnalysis(await getSession(analysis.session.id))} />
      </> : <>
        <div className="brief-item"><strong>作业完成进度：</strong>{analysis.result?.stage_progress?.stage_name || analysis.result?.report_brief?.topic || "已完成分析"}
          {analysis.result?.stage_progress && <> · 进度基准 {analysis.result.stage_progress.baseline_score} 分</>}
          <p className="hint">新一轮 {analysis.result?.question_plan?.filter(q => q.interview_focus !== "classroom_check").length || 0} 道作业主问题，开始前另抽1道课件课堂题。每个已确认完成的阶段1题，用白话聊方法，找出还不明白的地方；讲清楚就换题，需要帮助时最多延伸2轮，AI反思融入末题。直接复用已保存分析。</p>
          {analysis.result?.question_plan?.some(q => q.report_context) && <details className="report-interview-focus"><summary>查看本次围绕报告的答辩重点</summary>
            <p className="hint">报告声明不直接认定已实现，也不据此扩展到后续阶段。最后一题的延伸中会交流AI使用与独立验证。</p>
            {analysis.result.question_plan.filter(q => q.interview_focus !== "classroom_check").map((q, index) => <article className="brief-item" key={q.id || index}>
              <strong>{index + 1}. {q.focus} · {q.question_type === "choice" ? q.choice_evaluation === "reasoning" ? "选择思路并说明理由" : "选择题" : "开放题"}</strong>
              <p>{q.question}</p>{q.options?.map((option, i) => <p key={i}>{String.fromCharCode(65 + i)}. {option}</p>)}
              {q.evidence_hint && <p className="hint">报告依据：{q.evidence_hint}</p>}
            </article>)}
          </details>}
        </div>
        <label className="evaluation-round-select">选择问答轮次<select value={selectedId} disabled={busy || grading || loadingRound} onChange={event => void selectRound(event.target.value)}>
          <option value="">新一轮问答</option>
          {rounds.map(round => <option key={round.id} value={round.id}>{new Date(round.created_at).toLocaleString("zh-CN")} · {round.id.slice(0, 8)} · {roundStates[round.round_state || ""] || "已保存"}{round.final_score != null ? ` · ${round.final_score} 分` : ""}</option>)}
        </select></label>
        {currentRound && <p className="hint">当前轮次 {currentRound.session.id.slice(0, 8)} · {roundStates[currentRound.session.round_state || ""] || "已保存"}。再次开始会新建独立轮次。</p>}
        <VoiceQAConsole key={consoleKey} sessionId={analysis.session.id}
          disabled={grading || loadingRound}
          summary={currentRound?.result?.voice_qa_summary || ""}
          initialMessages={currentRound?.result?.voice_transcript || EMPTY_MESSAGES}
          defaultSaveMarkdown={currentRound?.session.save_markdown ?? analysis.session.save_markdown ?? false}
          onBusyChange={setBusy}
          onRoundCreated={round => { setCurrentRound(round); setSelectedId(round.session.id); setRounds(current => [round.session, ...current]); }}
          onSummary={refreshRound} />
        {currentRound && <>
          <EvaluationArchive session={currentRound.session} onChange={refreshRound} />
          {currentRound.result?._voice_error && <p className="message error">{currentRound.result._voice_error}</p>}
          <FinalScore result={currentRound.result} />
          {!busy && !currentRound.result?.final_assessment && !!currentRound.result?.voice_transcript?.some(item => item.role === "student") && <button type="button" className="secondary-button" disabled={grading} onClick={() => void retrySummary()}>{grading ? "正在生成总结…" : "为此轮记录重新生成总结评分"}</button>}
        </>}
        <details className="saved-analysis"><summary>查看已保存的完整作业分析与归档选项</summary>
          <LabAssessment result={analysis.result} />
          <EvaluationArchive session={analysis.session} onChange={async () => setAnalysis(await getSession(analysis.session.id))} />
          <details><summary>分析提示词与问题计划</summary><pre className="analysis-json">{JSON.stringify({ question_plan: analysis.result?.question_plan, voice_qa_prompt: analysis.result?.voice_qa_prompt }, null, 2)}</pre></details>
        </details>
        {analysis.result?.final_assessment && <details className="saved-analysis"><summary>查看原分析关联的历史评分（旧记录）</summary><FinalScore result={analysis.result} />{analysis.result.voice_qa_summary && <p className="qa-summary">{analysis.result.voice_qa_summary}</p>}</details>}
      </>}
    </>}
  </section>;
}
