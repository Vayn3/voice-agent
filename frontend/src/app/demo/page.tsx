"use client";

import { useEffect, useState } from "react";
import { VoiceQAConsole } from "@/app/student/VoiceQAConsole";
import { getCompilerDemo } from "@/lib/api";

const wellbeingLines = [
  ["压力来源", "最近两周，我每天都在赶期末复习和课程项目。"],
  ["情绪", "我晚上经常感到紧张，也比平时更容易烦躁。"],
  ["睡眠", "这两周我常常躺很久才能睡着，早上醒来还是很累。"],
  ["学习", "上课时我很难集中注意力，作业也比平时做得慢。"],
  ["应对方式", "我试过晚饭后散步，回来时会轻松一点。"],
  ["支持资源", "我想先找室友聊一聊，也愿意预约学校心理咨询中心。"],
];

export default function DemoPage() {
  const [compiler, setCompiler] = useState<Awaited<ReturnType<typeof getCompilerDemo>> | null>(null);
  const [error, setError] = useState("");
  const [compilerBusy, setCompilerBusy] = useState(false);
  const [wellbeingBusy, setWellbeingBusy] = useState(false);

  useEffect(() => {
    let active = true;
    getCompilerDemo().then(data => {
      if (active) setCompiler(data);
    }).catch(error => {
      if (active) setError(error instanceof Error ? error.message : "示例报告暂时无法读取。");
    });
    return () => { active = false; };
  }, []);

  return (
    <main className="workspace">
      <div className="page-head">
        <div>
          <h1>课程智能体演示</h1>
          <p className="hint">选择一门课程，听完问题后用麦克风回答。</p>
        </div>
      </div>
      <div className="demo-grid">
        <section id="compiler" className="panel flat" aria-labelledby="compiler-title">
          <h2 id="compiler-title">编译原理</h2>
          <p>阶段一 · 词法分析</p>
          <details className="demo-lines">
            <summary>学生台词</summary>
            <ol>
              <li>扫描器先读完整个单词，再查关键字表。表里有 if，但没有 ifx，所以把 ifx 作为一个标识符输出。</li>
            </ol>
          </details>
          {error ? <p className="message error" role="alert">{error}</p> : compiler ? <>
            <p className="hint">示例报告与配套材料已分析完成。</p>
            <VoiceQAConsole sessionId={compiler.analysis_id} scriptedDemo followPage={false}
              disabled={wellbeingBusy} onBusyChange={setCompilerBusy} />
          </> : <p role="status">正在读取已准备的示例报告…</p>}
        </section>
        <section id="wellbeing" className="panel flat" aria-labelledby="wellbeing-title">
          <h2 id="wellbeing-title">大学生心理教育</h2>
          <p>期末压力与校园支持</p>
          <p className="hint">问答前，结合学生基本情况、课堂作业报告等已有材料确定初步关注点。问答中，智能体根据学生的回答调整追问。</p>
          <div className="brief-item">
            <strong>示例学生 · 小林</strong>
            <p>大二，临近期末，近两周同时准备课程复习和课程项目。</p>
            <strong>本次关注</strong>
            <p>了解压力持续时间、情绪和睡眠的变化，以及这些变化对学习的影响。再了解学生试过的应对办法和可以联系的支持资源。</p>
          </div>
          <details className="demo-lines">
            <summary>学生台词</summary>
            <ol>
              {wellbeingLines.map(([topic, line]) => <li key={topic}><strong>{topic}</strong>　{line}</li>)}
            </ol>
          </details>
          <VoiceQAConsole courseId="PSY2026" followPage={false}
            disabled={compilerBusy} onBusyChange={setWellbeingBusy} />
        </section>
      </div>
    </main>
  );
}
