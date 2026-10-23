"use client";

import { useParams } from "next/navigation";
import { RequireRole } from "@/app/RequireRole";
import { EvaluationWorkspace } from "../EvaluationWorkspace";

export default function EvaluationDetailPage() {
  const params = useParams<{ sessionId: string }>();
  return <RequireRole roles={["teacher", "admin", "student"]}>{() => <EvaluationWorkspace key={params.sessionId} analysisId={params.sessionId} />}</RequireRole>;
}
