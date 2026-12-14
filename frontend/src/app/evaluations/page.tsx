"use client";

import Link from "next/link";
import { FormEvent, useEffect, useRef, useState } from "react";
import { RequireRole } from "@/app/RequireRole";
import { createBatchAnalyses, deleteAnalysis, getAnalysisBatch, listAnalyses, listCourses, previewAnalysisDeletion, retryAnalysis } from "@/lib/api";
import { WELLBEING_MODE } from "@/app/WellbeingDemo";
import type { AnalysisBatch, AnalysisDeletionPreview, CourseSummary, SessionSummary } from "@/types/api";

type StudentEntry = { key: string; student_name: string; student_number: string; files: File[] };
const newEntry = (): StudentEntry => ({ key: crypto.randomUUID(), student_name: "", student_number: "", files: [] });
const statusNames: Record<string, string> = { pending: "排队等待分析", processing: "分析中", completed: "分析已保存", failed: "分析失败" };

export default function EvaluationsPage() {
  return <RequireRole roles={["teacher", "admin", "student"]}>{() => <EvaluationLibrary />}</RequireRole>;
}

function EvaluationLibrary() {
  const [courses, setCourses] = useState<CourseSummary[]>([]);
  const [courseId, setCourseId] = useState("");
  const [entries, setEntries] = useState<StudentEntry[]>([]);
  const [saveMarkdown, setSaveMarkdown] = useState(false);
  const [analyses, setAnalyses] = useState<SessionSummary[]>([]);
  const [batch, setBatch] = useState<AnalysisBatch | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [message, setMessage] = useState("");
  const [search, setSearch] = useState("");
  const [filterCourse, setFilterCourse] = useState("");
  const [deleteTarget, setDeleteTarget] = useState<AnalysisDeletionPreview | null>(null);
  const [loadingDeleteId, setLoadingDeleteId] = useState("");
  const [deleting, setDeleting] = useState(false);
  const [deleteError, setDeleteError] = useState("");
  const deleteDialogRef = useRef<HTMLDialogElement | null>(null);
  const deletedIdsRef = useRef(new Set<string>());
  const pending = analyses.some(item => item.status === "pending" || item.status === "processing");

  async function refresh() {
    setAnalyses((await listAnalyses()).filter(item => !deletedIdsRef.current.has(item.id)));
  }
  useEffect(() => {
    const dialog = deleteDialogRef.current;
    if (deleteTarget && dialog && !dialog.open) dialog.showModal();
  }, [deleteTarget]);
  useEffect(() => {
    setEntries([newEntry()]);
    Promise.all([listCourses(), listAnalyses()]).then(([available, saved]) => {
      const reportCourses = available.filter(course => course.assignment_spec?.evaluation_mode !== WELLBEING_MODE);
      setCourses(reportCourses); setCourseId(reportCourses[0]?.id || ""); setAnalyses(saved.filter(item => !deletedIdsRef.current.has(item.id)));
    }).catch(error => setMessage(error.message));
    const lastBatch = window.localStorage.getItem("voice-ta-last-analysis-batch");
    if (lastBatch) getAnalysisBatch(lastBatch).then(setBatch).catch(() => {});
    const onFocus = () => { refresh().catch(error => setMessage(error.message)); };
    window.addEventListener("focus", onFocus);
    return () => window.removeEventListener("focus", onFocus);
  }, []);
  useEffect(() => {
    if (!pending) return;
    const timer = window.setInterval(() => {
      refresh().then(() => batch && getAnalysisBatch(batch.id).then(setBatch)).catch(error => setMessage(error.message));
    }, 3000);
    return () => window.clearInterval(timer);
  }, [pending, batch?.id]);

  function updateEntry(key: string, patch: Partial<StudentEntry>) {
    setEntries(current => current.map(entry => entry.key === key ? { ...entry, ...patch } : entry));
  }
  function importZips(files: File[]) {
    const zipped = files.filter(file => file.name.toLowerCase().endsWith(".zip"));
    const added = zipped.map(file => {
      const base = file.name.replace(/\.zip$/i, "");
      const match = base.match(/^(\d{4,})[ _-]+(.+)$/);
      return { ...newEntry(), student_number: match?.[1] || "", student_name: match?.[2] || base, files: [file] };
    });
    setEntries(current => [...current.filter(entry => entry.student_name || entry.files.length), ...added]);
    if (zipped.length !== files.length) setMessage("批量导入只接收 ZIP，其他材料可在学生条目中添加。");
  }
  async function submit(event: FormEvent) {
    event.preventDefault();
    setMessage("");
    if (!entries.length || entries.some(entry => !entry.student_name.trim() || !entry.files.length)) {
      setMessage("请为每位学生填写姓名，并选择至少一份报告、源码或 ZIP。"); return;
    }
    const data = new FormData();
    let index = 0;
    data.set("students", JSON.stringify(entries.map(entry => ({
      student_name: entry.student_name.trim(), student_number: entry.student_number.trim(),
      file_indices: entry.files.map(file => { data.append("submission_files", file); return index++; })
    }))));
    data.set("save_markdown", String(saveMarkdown));
    setSubmitting(true);
    try {
      const created = await createBatchAnalyses(courseId, data);
      setBatch(created);
      window.localStorage.setItem("voice-ta-last-analysis-batch", created.id);
      setEntries([newEntry()]);
      await refresh();
      setMessage("材料已分学生接收，后台按队列分析。可以离开页面，稍后从分析库选择学生直接问答。");
    } catch (error) { setMessage(error instanceof Error ? error.message : "批量提交失败"); }
    finally { setSubmitting(false); }
  }
  async function openDelete(item: SessionSummary) {
    setLoadingDeleteId(item.id); setDeleteError(""); setMessage("");
    try { setDeleteTarget(await previewAnalysisDeletion(item.id)); }
    catch (error) { setMessage(error instanceof Error ? error.message : "无法读取删除范围"); }
    finally { setLoadingDeleteId(""); }
  }
  async function confirmDelete() {
    if (!deleteTarget || deleting) return;
    setDeleting(true); setDeleteError("");
    try {
      let result;
      try { result = await deleteAnalysis(deleteTarget.id); }
      catch (error) {
        setDeleteError(error instanceof Error ? error.message : "删除失败，请重试");
        await refresh().catch(() => {});
        return;
      }
      deletedIdsRef.current.add(deleteTarget.id);
      setAnalyses(current => current.filter(item => item.id !== deleteTarget.id));
      const successMessage = `已删除 ${deleteTarget.student_name} 的该份分析、${result.interview_count} 轮问答、${result.qa_record_count} 条问答记录及对应本地文件。`;
      setMessage(successMessage);
      setDeleteTarget(null);
      try {
        await refresh();
        if (batch) {
          try { setBatch(await getAnalysisBatch(batch.id)); }
          catch (error) {
            if (error instanceof Error && error.message.includes("批次不存在")) {
              setBatch(null); window.localStorage.removeItem("voice-ta-last-analysis-batch");
            } else throw error;
          }
        }
      } catch { setMessage(`${successMessage} 列表刷新失败，可稍后点击“刷新分析库”。`); }
    } finally { setDeleting(false); }
  }
  const filtered = analyses.filter(item => (!filterCourse || item.course_id === filterCourse) &&
    `${item.student_name} ${item.student_number || ""} ${item.original_filename}`.toLowerCase().includes(search.toLowerCase()));

  return <section className="workspace evaluation-library">
    <div className="page-head"><div><p className="eyebrow">分析库与独立答辩</p><h1>批量分析与学生评价</h1></div></div>
    <p className="hint">先批量保存学生作业分析，再随时选择一份分析开始问答；每一轮文字、总结和评分独立保存。</p>
    {message && <p className="message" role="status">{message}</p>}
    <details className="batch-upload" open>
      <summary>批量添加学生作业</summary>
      <form className="form" onSubmit={submit}>
        <label>本批课程<select value={courseId} onChange={event => setCourseId(event.target.value)} disabled={submitting} required>
          {courses.map(course => <option key={course.id} value={course.id}>{course.name} · {course.assignment_name}</option>)}
        </select></label>
        <p className="hint">每位学生一行，可选多个文件或 ZIP。一次最多 50 位学生、200 个上传文件，总计 200MB；单个上传文件限 20MB，每人解压材料限 40MB。源码只读取分析。</p>
        <label className="batch-zip-import">一次导入多个学生 ZIP（建议文件名为“学号_姓名.zip”，导入后请核对）
          <input type="file" accept=".zip" multiple disabled={submitting} onChange={event => { importZips(Array.from(event.target.files || [])); event.target.value = ""; }} />
        </label>
        <div className="batch-student-list">
          {entries.map((entry, index) => <fieldset key={entry.key} disabled={submitting} className="batch-student">
            <legend>学生 {index + 1}</legend>
            <div className="grid two"><label>姓名<input required maxLength={64} value={entry.student_name} onChange={event => updateEntry(entry.key, { student_name: event.target.value })} /></label>
              <label>学号（同名学生必填）<input maxLength={64} value={entry.student_number} onChange={event => updateEntry(entry.key, { student_number: event.target.value })} /></label></div>
            <label>报告、源码和相关文件（可多选，也可选 ZIP）<input type="file" multiple onChange={event => { updateEntry(entry.key, { files: [...entry.files, ...Array.from(event.target.files || [])] }); event.target.value = ""; }} /></label>
            {entry.files.length > 0 && <ul className="batch-file-list">{entry.files.map((file, fileIndex) => <li key={`${file.name}-${fileIndex}`}><span>{file.name} · {(file.size / 1024).toFixed(1)} KB</span><button type="button" className="secondary-button" onClick={() => updateEntry(entry.key, { files: entry.files.filter((_, i) => i !== fileIndex) })}>移除文件</button></li>)}</ul>}
            <button type="button" className="secondary-button" onClick={() => setEntries(current => current.filter(item => item.key !== entry.key))}>移除此学生</button>
          </fieldset>)}
        </div>
        <button type="button" className="secondary-button" disabled={submitting || entries.length >= 50} onClick={() => setEntries(current => [...current, newEntry()])}>添加一位学生</button>
        <label className="check-label"><input type="checkbox" checked={saveMarkdown} disabled={submitting} onChange={event => setSaveMarkdown(event.target.checked)} />自动保存各学生分析为 Markdown，新问答默认继承归档选项</label>
        <p className="hint">Markdown 保存到本机 data/student-evaluations/ 的对应学生文件夹，该目录已忽略，不会提交到 Git。</p>
        <button className="primary-button" type="submit" disabled={submitting || !courseId || !entries.length}>{submitting ? "正在接收材料…" : `提交并分析 ${entries.length} 位学生的作业`}</button>
      </form>
    </details>
    {batch && <div className="brief-item batch-results"><h2>最近一批接收结果</h2><p className="hint">批次 {batch.id.slice(0, 8)} · {batch.items.length} 位学生</p>
      <ul>{batch.items.map((item, index) => <li key={index}>{item.student_number} {item.student_name}：{item.error || statusNames[item.session?.status || "pending"]}{item.session_id && <> · <Link href={`/evaluations/${item.session_id}`}>查看分析 / 进入问答</Link></>}</li>)}</ul>
    </div>}
    <div className="panel-head"><h2>已保存的学生分析</h2><button type="button" className="secondary-button" onClick={() => refresh().catch(error => setMessage(error.message))}>刷新分析库</button></div>
    <div className="grid two evaluation-filters"><label>搜索学生或文件<input value={search} onChange={event => setSearch(event.target.value)} placeholder="姓名、学号、文件名" /></label>
      <label>筛选课程<select value={filterCourse} onChange={event => setFilterCourse(event.target.value)}><option value="">全部课程</option>{courses.map(course => <option key={course.id} value={course.id}>{course.name}</option>)}</select></label></div>
    <div className="analysis-library-list">
      {filtered.map(item => <article className="brief-item analysis-library-item" key={item.id} data-testid={`analysis-${item.id}`}>
        <div><h3>{item.student_name}{item.student_number ? ` · ${item.student_number}` : ""}</h3><p>{item.course_name} · {item.original_filename}</p>
          <p className="hint">{new Date(item.created_at).toLocaleString("zh-CN")} · 分析 {item.id.slice(0, 8)} · {item.deletion_pending ? "删除未完成，请重试删除" : statusNames[item.status]}</p>
          {item.analysis_progress && item.status === "processing" && <p className="hint">已审查 {item.analysis_progress.completed_files ?? 0}/{item.analysis_progress.total_files} 个文件 · {item.analysis_progress.elapsed_seconds} 秒</p>}
          {item.error && <p className="message error">{item.error}</p>}
          {item.markdown_error && <p className="message error">Markdown 保存失败：{item.markdown_error}</p>}
          {item.deletion_error && <p className="message error">{item.deletion_error}</p>}
        </div>
        <div className="student-action-row">{!item.deletion_pending && <Link className={item.status === "completed" ? "primary-button" : "secondary-button"} href={`/evaluations/${item.id}`}>{item.status === "completed" ? "选择分析，进入独立问答" : "查看分析状态"}</Link>}
          {item.status === "failed" && !item.deletion_pending && <button type="button" className="secondary-button" onClick={() => retryAnalysis(item.id).then(refresh).catch(error => setMessage(error.message))}>重试分析</button>}
          <button type="button" className="secondary-button danger-button" disabled={!!loadingDeleteId || deleting} onClick={() => void openDelete(item)}>{loadingDeleteId === item.id ? "正在核对…" : item.deletion_pending ? "重试删除" : "删除分析"}</button></div>
      </article>)}
      {!filtered.length && <p className="empty">暂无匹配分析。上传后会自动保存在这里。</p>}
    </div>
    {deleteTarget && <dialog ref={deleteDialogRef} className="analysis-delete-dialog" aria-labelledby="analysis-delete-title"
      onCancel={event => { event.preventDefault(); if (!deleting) setDeleteTarget(null); }}>
      <h2 id="analysis-delete-title">删除该份分析及相关文件？</h2>
      <p><strong>{deleteTarget.student_name}</strong> · {deleteTarget.original_filename}</p>
      <p className="hint">分析编号：{deleteTarget.id}</p>
      <p>将永久删除此分析、关联的 {deleteTarget.interview_count} 轮问答与 {deleteTarget.qa_record_count} 条问答记录、总结评分，以及上传到本系统的材料副本和生成的 Markdown 归档。此操作无法撤销。</p>
      {deleteError && <p className="message error" role="alert">{deleteError}</p>}
      <div className="student-action-row">
        <button type="button" className="secondary-button" autoFocus disabled={deleting} onClick={() => setDeleteTarget(null)}>取消</button>
        <button type="button" className="danger-button primary-button" disabled={deleting} onClick={() => void confirmDelete()}>{deleting ? "正在删除记录与文件…" : deleteError ? "重试删除" : "确认删除分析和文件"}</button>
      </div>
    </dialog>}
  </section>;
}
