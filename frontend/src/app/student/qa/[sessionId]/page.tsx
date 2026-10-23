"use client";

import { useParams } from "next/navigation";
import { RequireRole } from "@/app/RequireRole";
import { EvaluationWorkspace } from "@/app/evaluations/EvaluationWorkspace";

export default function StudentQAPage() {
  const params = useParams<{ sessionId: string }>();
  return <RequireRole roles={["student"]}>{() => <EvaluationWorkspace key={params.sessionId} analysisId={params.sessionId} showStudentCourses />}</RequireRole>;
}
