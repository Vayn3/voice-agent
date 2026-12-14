"use client";

import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { createInterview, createVoiceQASummary, voiceQAWebSocketUrl, wellbeingVoiceWebSocketUrl } from "@/lib/api";
import type { AnalysisResponse, VoiceMessage } from "@/types/api";
import { VoiceAudio, type VoiceAudioStats } from "@/lib/voice-audio";

type InterviewProgress = {
  main_questions_asked: number;
  total_main_questions: number;
  follow_up_questions_asked: number;
  stage_name: string;
  stage_main_questions: number;
  stage_main_questions_asked: number;
  follow_ups_this_question: number;
  question_kind: "main" | "hint" | "dialogue";
  interaction_style?: string;
  max_dialogue_rounds?: number;
  question_source?: "classroom" | "report";
  classroom_questions_asked?: number;
  total_classroom_questions?: number;
};

type WellbeingReport = {
  observations: { label: string; quote: string | null }[];
  conclusion: string;
  next_step: string;
};

export function VoiceQAConsole({
  sessionId,
  courseId,
  summary,
  onSummary,
  onRoundCreated,
  onBusyChange,
  initialMessages,
  scriptedDemo = false,
  followPage = true,
  defaultSaveMarkdown = false,
  disabled = false
}: ({ sessionId: string; courseId?: never; onSummary?: (roundId?: string) => Promise<void> }
  | { courseId: string; sessionId?: never; onSummary?: never }) & {
  summary?: string;
  onRoundCreated?: (round: AnalysisResponse) => void;
  onBusyChange?: (busy: boolean) => void;
  initialMessages?: VoiceMessage[];
  defaultSaveMarkdown?: boolean;
  scriptedDemo?: boolean;
  followPage?: boolean;
  disabled?: boolean;
}) {
  const [running, setRunning] = useState(false);
  const [summarizing, setSummarizing] = useState(false);
  const [status, setStatus] = useState(summary ? "已有问答总结，可以再次开始语音问答" : "等待开始");
  const [messages, setMessages] = useState<VoiceMessage[]>(initialMessages || []);
  const [saveMarkdown, setSaveMarkdown] = useState(defaultSaveMarkdown);
  const roundSessionRef = useRef(sessionId ?? "");
  const [followLatest, setFollowLatest] = useState(true);
  const voiceLogRef = useRef<HTMLDivElement | null>(null);
  const voiceContentRef = useRef<HTMLDivElement | null>(null);
  const voiceEndRef = useRef<HTMLDivElement | null>(null);
  const wsRef = useRef<WebSocket | null>(null);
  const audioRef = useRef<VoiceAudio | null>(null);
  const activeRef = useRef(false);
  const generationRef = useRef(0);
  const readyRef = useRef(false);
  const endingRef = useRef(false);
  const drainingRef = useRef(false);
  const [audioStats, setAudioStats] = useState<VoiceAudioStats | null>(null);
  const [questionsAsked, setQuestionsAsked] = useState(0);
  const [interviewProgress, setInterviewProgress] = useState<InterviewProgress | null>(null);
  const [wellbeingReport, setWellbeingReport] = useState<WellbeingReport | null>(null);
  const isDemo = !!courseId || scriptedDemo;

  useEffect(() => () => cleanupVoiceQA(), []);
  useEffect(() => { onBusyChange?.(running || summarizing); }, [running, summarizing, onBusyChange]);
  useEffect(() => {
    if (!activeRef.current && initialMessages) setMessages(initialMessages);
  }, [initialMessages]);
  useEffect(() => {
    if (!activeRef.current) setSaveMarkdown(defaultSaveMarkdown);
  }, [defaultSaveMarkdown]);

  function scrollToLatest() {
    const log = voiceLogRef.current;
    const end = voiceEndRef.current;
    if (!log || !end || !voiceContentRef.current?.querySelector(".voice-line")) return;
    log.scrollTop = log.scrollHeight;
    if (followPage) end.scrollIntoView({ block: "nearest", inline: "nearest", behavior: "auto" });
  }

  useLayoutEffect(() => {
    if (followLatest) scrollToLatest();
  }, [messages, followLatest, interviewProgress, followPage]);

  useEffect(() => {
    if (!followLatest) return;
    let frame = 0;
    const follow = () => {
      cancelAnimationFrame(frame);
      frame = requestAnimationFrame(scrollToLatest);
    };
    const observer = new ResizeObserver(follow);
    if (voiceLogRef.current) {
      observer.observe(voiceLogRef.current);
      if (voiceLogRef.current.parentElement) observer.observe(voiceLogRef.current.parentElement);
    }
    if (voiceContentRef.current) observer.observe(voiceContentRef.current);
    window.addEventListener("resize", follow);
    window.visualViewport?.addEventListener("resize", follow);
    document.addEventListener("visibilitychange", follow);
    return () => {
      cancelAnimationFrame(frame);
      observer.disconnect();
      window.removeEventListener("resize", follow);
      window.visualViewport?.removeEventListener("resize", follow);
      document.removeEventListener("visibilitychange", follow);
    };
  }, [followLatest, followPage]);

  async function startVoiceQA() {
    if (activeRef.current || disabled) return;
    activeRef.current = true;
    const generation = ++generationRef.current;
    setFollowLatest(true);
    setMessages([]);
    setAudioStats(null);
    setQuestionsAsked(0);
    setInterviewProgress(null);
    setWellbeingReport(null);
    setStatus(isDemo ? "正在准备实时语音问答" : "正在复用作业分析，准备本轮报告答辩重点");
    setRunning(true);
    endingRef.current = false;
    drainingRef.current = false;
    readyRef.current = false;

    try {
      if (sessionId) {
        const round = await createInterview(sessionId, saveMarkdown, scriptedDemo);
        if (generation !== generationRef.current) return;
        roundSessionRef.current = round.session.id;
        onRoundCreated?.(round);
      }
      setStatus("正在连接实时语音服务");
      const audio = await VoiceAudio.create(setAudioStats);
      if (generation !== generationRef.current) { audio.close(); return; }
      audioRef.current = audio;
    } catch (error) {
      if (generation !== generationRef.current) return;
      setStatus(error instanceof Error ? error.message : "无法初始化音频播放");
      cleanupVoiceQA();
      return;
    }

    const url = courseId ? wellbeingVoiceWebSocketUrl(courseId) : voiceQAWebSocketUrl(roundSessionRef.current);
    const websocket = new WebSocket(url);
    websocket.binaryType = "arraybuffer";
    wsRef.current = websocket;

    websocket.onopen = async () => {
      try {
        await audioRef.current?.startMicrophone((frame) => {
          if (endingRef.current || !readyRef.current || websocket.readyState !== WebSocket.OPEN) return;
          if (websocket.bufferedAmount > 32_000) {
            setStatus("语音发送持续拥堵，请检查网络后重新开始问答");
            cleanupVoiceQA();
            return;
          }
          websocket.send(frame);
        });
      } catch (error) {
        if (generation !== generationRef.current) return;
        setStatus(error instanceof Error ? error.message : "无法打开麦克风");
        cleanupVoiceQA();
      }
    };

    websocket.onmessage = async (event) => {
      if (generation !== generationRef.current) return;
      if (typeof event.data === "string") {
        const payload = JSON.parse(event.data);
        if (payload.type === "ready") {
          readyRef.current = true;
          setStatus(courseId ? "对话已连接，请听完问题后用麦克风回答" : "对话已连接，我们一起聊聊你的实现思路");
        } else if (payload.type === "audio_start") {
          readyRef.current = true;
          setStatus(endingRef.current && isDemo ? "正在播放本轮反馈" : "我们继续聊，你也可以随时补充或说“跳过”");
          audioRef.current?.beginTurn();
        } else if (payload.type === "thinking") {
          readyRef.current = false;
          setStatus(payload.message || "正在结合你的回答继续交流");
        } else if (payload.type === "audio_end") {
          audioRef.current?.endTurn();
        } else if (payload.type === "listening") {
          setStatus(payload.message || "正在等待你继续回答，可以慢慢想");
        } else if (payload.type === "interrupted") {
          audioRef.current?.interrupt();
        } else if (payload.type === "interview_progress") {
          setQuestionsAsked(payload.questions_asked);
          if (typeof payload.total_main_questions === "number") setInterviewProgress(payload);
        } else if (payload.type === "model_text") {
          setMessages((current) => [...current, { role: "teacher", text: payload.text }]);
          if (payload.ended) {
            endingRef.current = true;
            stopMicrophone();
            setStatus(isDemo ? "正在播放本轮反馈" : "检测到问答结束，已停止麦克风，正在生成总结");
          }
        } else if (payload.type === "user_text") {
          if (endingRef.current) return;
          setMessages((current) => [...current, { role: "student", text: payload.text }]);
        } else if (payload.type === "done") {
          if (payload.reason === "question_limit") {
            setMessages((current) => [...current, { role: "system", text: "已达到本轮提问上限，保留最后回答并生成总结。" }]);
          }
          drainingRef.current = true;
          endingRef.current = true;
          stopMicrophone();
          await audioRef.current?.drain();
          if (generation !== generationRef.current) return;
          cleanupVoiceQA();
          if (isDemo) {
            if (courseId && payload.wellbeing_report) setWellbeingReport(payload.wellbeing_report);
            setStatus(payload.reason === "user_stopped" ? "问答已结束" : "问答已完成");
          } else {
            await generateSummary();
          }
        } else if (payload.type === "error") {
          setStatus(payload.message || "实时问答出错");
          cleanupVoiceQA();
        }
      } else {
        audioRef.current?.pushAudio(event.data);
      }
    };

    websocket.onerror = () => {
      if (generation !== generationRef.current) return;
      setStatus("实时问答连接失败");
      cleanupVoiceQA();
    };
    websocket.onclose = () => {
      if (generation !== generationRef.current || drainingRef.current) return;
      setStatus("语音连接已断开，请重新开始问答");
      cleanupVoiceQA();
    };
  }

  async function generateSummary() {
    const roundId = roundSessionRef.current;
    if (!roundId || !onSummary) return;
    setSummarizing(true);
    try {
      const payload = await createVoiceQASummary(roundId);
      setMessages((current) => [
        ...current,
        { role: "system", text: `总结已生成，共整理 ${payload.qa_records.length} 条问答记录。` }
      ]);
      setStatus("问答总结已生成");
      await onSummary(roundId);
    } catch (error) {
      setStatus(error instanceof Error ? error.message : "总结生成失败");
      await onSummary(roundId).catch(() => {});
    } finally {
      setSummarizing(false);
    }
  }

  function stopVoiceQA() {
    setStatus(isDemo ? "正在结束问答" : "正在结束问答并整理记录");
    endingRef.current = true;
    stopMicrophone();
    audioRef.current?.interrupt();
    if (wsRef.current?.readyState === WebSocket.OPEN) {
      wsRef.current.send(JSON.stringify({ type: "finish" }));
    } else {
      cleanupVoiceQA();
      setStatus("问答连接尚未就绪，已取消");
    }
  }

  function stopMicrophone() {
    audioRef.current?.stopMicrophone();
  }

  function cleanupVoiceQA() {
    generationRef.current++;
    activeRef.current = readyRef.current = false;
    audioRef.current?.close();
    audioRef.current = null;
    if (wsRef.current) {
      wsRef.current.onopen = wsRef.current.onmessage = wsRef.current.onerror = wsRef.current.onclose = null;
      wsRef.current.close();
    }
    wsRef.current = null;
    setRunning(false);
  }

  return (
    <div className="voice-console">
      {!isDemo && <>
        <label className="check-label">
          <input type="checkbox" checked={saveMarkdown} disabled={running || summarizing}
            onChange={(event) => setSaveMarkdown(event.target.checked)} />
          自动将本轮分析、全部语音文字和总结评分保存为 Markdown
        </label>
        <p className="hint">每次开始都会新建一轮独立问答，复用已保存的作业分析。</p>
      </>}
      <div className="voice-actions">
        <button className="primary-button" type="button" disabled={running || summarizing || disabled} onClick={startVoiceQA}>
          {running ? "问答进行中" : summary ? "再次开始实时问答" : "开始实时问答"}
        </button>
        <button className="secondary-button" type="button" disabled={!running} onClick={stopVoiceQA}>
          {isDemo ? "结束问答" : "结束问答并生成总结"}
        </button>
      </div>
      <p className="hint" role="status">{status}{running && !interviewProgress ? ` · 已提问 ${questionsAsked} 次` : ""}</p>
      {interviewProgress && !scriptedDemo && <div className="hint" role="status" aria-live="polite">
        <div>{interviewProgress.stage_name} · {interviewProgress.question_source === "classroom" ?
          `课堂题 ${interviewProgress.classroom_questions_asked}/${interviewProgress.total_classroom_questions}` :
          `主问题 ${interviewProgress.stage_main_questions_asked}/${interviewProgress.stage_main_questions}`}</div>
        <div>作业主问题 {interviewProgress.main_questions_asked}/{interviewProgress.total_main_questions}
          {!!interviewProgress.total_classroom_questions && ` · 课堂题 ${interviewProgress.classroom_questions_asked}/${interviewProgress.total_classroom_questions}`} ·
          {interviewProgress.interaction_style === "socratic" ? "延伸交流累计" : "提示题累计"} {interviewProgress.follow_up_questions_asked} 次（不计入主问题）
          {interviewProgress.follow_ups_this_question > 0 ? ` · 本题第${interviewProgress.follow_ups_this_question}轮交流，最多${interviewProgress.max_dialogue_rounds ?? 3}轮` : ""}</div>
      </div>}
      {audioStats && (
        <details className="hint">
          <summary>音频连接状态</summary>
          <p>待播放音频 {Math.round(audioStats.bufferedMs)} 毫秒 · 缓冲目标 {audioStats.targetMs} 毫秒 ·
            播放缓冲耗尽 {audioStats.underruns} 次 · 包间隔最大 {Math.round(audioStats.maxPacketGapMs)} 毫秒</p>
        </details>
      )}
      <div className="voice-follow-controls">
        <label>
          <input type="checkbox" checked={followLatest} onChange={(event) => setFollowLatest(event.target.checked)} />
          自动跟随最新文字
        </label>
        <button className="secondary-button" type="button" onClick={() => {
          setFollowLatest(true);
          scrollToLatest();
        }}>回到最新</button>
      </div>
      <div className="voice-log" ref={voiceLogRef}>
        <div className="voice-log-content" ref={voiceContentRef}>
          {messages.length ? (
            messages.map((message, index) => (
              <div className={`voice-line ${message.role}`} key={`${message.role}-${index}`}>
                <strong>{message.role === "teacher" ? "语音助教" : message.role === "student" ? "学生" : "系统"}</strong>
                <p>{message.text}</p>
              </div>
            ))
          ) : (
            <div className="empty">开始后，实时识别到的问答记录会显示在这里。</div>
          )}
          <div ref={voiceEndRef} className="voice-log-end" aria-hidden="true" />
        </div>
      </div>
      {wellbeingReport && <article className="brief-item" aria-label="心理健康教育反馈报告">
        <h3>心理健康教育反馈报告</h3>
        <p className="hint">依据本轮虚构角色自述整理，供课堂讨论和了解求助途径。</p>
        {wellbeingReport.observations.length > 0 && <dl className="wellbeing-observations">
          {wellbeingReport.observations.map(({ label, quote }) => <div key={label}>
            <dt>{label}</dt><dd>{quote ? `“${quote}”` : "本轮未获取明确描述"}</dd>
          </div>)}
        </dl>}
        <strong>课堂综合观察</strong>
        <p>{wellbeingReport.conclusion}</p>
        <strong>建议的下一步</strong>
        <p>{wellbeingReport.next_step}</p>
      </article>}
      {summary && (
        <div className="brief-item">
          <strong>问答总结报告</strong>
          <p className="qa-summary">{summary}</p>
        </div>
      )}
    </div>
  );
}
