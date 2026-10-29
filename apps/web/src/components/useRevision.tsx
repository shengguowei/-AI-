import { useState } from "react";
import type { AgentOutput, Envelope } from "../api/client";
import { RevisionPanel } from "./RevisionPanel";

/**
 * 把「人工修订」挂到任意 Agent 页面上的最小胶水。
 *
 * 四个页面（A1~A4）都要这套东西，抽出来避免复制四份不一致的实现。
 */
export function useRevision(
  result: Envelope<AgentOutput> | null,
  setResult: (updater: (prev: Envelope<AgentOutput> | null) => Envelope<AgentOutput> | null) => void,
) {
  const [open, setOpen] = useState(false);
  const runId = result?.meta?.run_id ?? null;

  const panel = (
    <RevisionPanel
      open={open}
      runId={runId}
      output={result?.data ?? null}
      onClose={() => setOpen(false)}
      onApplied={(output) =>
        setResult((prev) => (prev ? { ...prev, data: output } : prev))
      }
    />
  );

  return {
    openRevision: () => setOpen(true),
    revisionPanel: panel,
    canRevise: Boolean(runId),
    revisionNo: result?.data.revision_no ?? 0,
  };
}
