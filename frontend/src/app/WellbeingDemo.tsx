"use client";

import { VoiceQAConsole } from "@/app/student/VoiceQAConsole";

export const WELLBEING_MODE = "wellbeing_demo";

export function WellbeingDemo({ courseId, disabled, onBusyChange }: {
  courseId: string;
  disabled?: boolean;
  onBusyChange?: (busy: boolean) => void;
}) {
  return (
    <div className="brief-list">
      <p className="hint">扮演虚构学生小林，听完问题后直接用麦克风回答。完成后会看到一份课堂反馈报告。语音识别和反馈由模型服务处理，对话与报告不会保存到课程记录。</p>
      <VoiceQAConsole courseId={courseId} disabled={disabled} onBusyChange={onBusyChange} />
    </div>
  );
}
