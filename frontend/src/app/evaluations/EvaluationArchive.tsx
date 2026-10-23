"use client";

import { useState } from "react";
import { evaluationMarkdownUrl, saveEvaluationMarkdown, setArchivePreference } from "@/lib/api";
import type { SessionSummary } from "@/types/api";

export function EvaluationArchive({ session, onChange }: { session: SessionSummary; onChange: () => Promise<void> }) {
  const [saving, setSaving] = useState(false);
  const [message, setMessage] = useState("");
  async function save(enabled: boolean, manual = false) {
    setSaving(true);
    setMessage("");
    try {
      const updated = manual ? await saveEvaluationMarkdown(session.id) : await setArchivePreference(session.id, enabled);
      await onChange();
      setMessage(updated.markdown_error ? `归档失败：${updated.markdown_error}` : enabled ? "已保存到该学生的评价文件夹，后续结果会自动更新。" : "已关闭后续自动归档，已有文件保留。");
    } catch (error) {
      setMessage(error instanceof Error ? error.message : "保存失败");
    } finally { setSaving(false); }
  }
  return <div className="evaluation-archive brief-item">
    <label className="check-label">
      <input type="checkbox" checked={!!session.save_markdown} disabled={saving} onChange={event => void save(event.target.checked)} />
      {session.source_analysis_id ? "自动保存本轮完整 Markdown" : "自动保存作业分析 Markdown（新问答默认继承）"}
    </label>
    <div className="student-action-row">
      <button type="button" className="secondary-button" disabled={saving} onClick={() => void save(true, true)}>{saving ? "正在保存…" : "保存 Markdown 到学生评价文件夹"}</button>
      {session.markdown_path && <a className="secondary-button" href={evaluationMarkdownUrl(session.id)} download>下载 Markdown</a>}
    </div>
    {session.markdown_path && <p className="archive-path">保存位置：{session.markdown_path}</p>}
    {(message || session.markdown_error) && <p className="hint" role="status">{message || session.markdown_error}</p>}
  </div>;
}
