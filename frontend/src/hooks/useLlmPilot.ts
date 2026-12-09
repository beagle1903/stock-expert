import { useCallback, useEffect, useRef, useState } from "react";
import type { LlmPilotRepository } from "../data/llmPilotRepository";
import { resolveSelectedRunId } from "../data/llmPilotViewModel.mjs";
import { createLatestRequestGuard } from "../data/strategyEvidenceViewModel.mjs";
import type { LlmPilotPayload, LlmRunDetail } from "../domain/llmPilot";

type LoadStatus = "idle" | "loading" | "loaded" | "error";

export function useLlmPilot(repository: LlmPilotRepository, enabled: boolean) {
  const [payload, setPayload] = useState<LlmPilotPayload | null>(null);
  const [requestedPilot, setRequestedPilot] = useState<string | null>(null);
  const [selectedRunId, setSelectedRunId] = useState<number | null>(null);
  const [detail, setDetail] = useState<LlmRunDetail | null>(null);
  const [status, setStatus] = useState<LoadStatus>("idle");
  const [detailStatus, setDetailStatus] = useState<LoadStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const [detailError, setDetailError] = useState<string | null>(null);
  const pilotGuard = useRef(createLatestRequestGuard());
  const detailGuard = useRef(createLatestRequestGuard());

  const loadPilot = useCallback(async () => {
    const requestId = pilotGuard.current.begin();
    setStatus("loading");
    setError(null);
    try {
      const nextPayload = await repository.loadPilot(requestedPilot);
      if (!pilotGuard.current.isLatest(requestId)) return;
      setPayload(nextPayload);
      setStatus("loaded");
      setSelectedRunId((current) => resolveSelectedRunId(nextPayload.sessions, current));
    } catch (loadError) {
      if (!pilotGuard.current.isLatest(requestId)) return;
      setStatus("error");
      setError(loadError instanceof Error ? loadError.message : "LLM pilot evidence could not be loaded.");
    }
  }, [repository, requestedPilot]);

  useEffect(() => {
    if (enabled) {
      void loadPilot();
    } else {
      pilotGuard.current.invalidate();
      detailGuard.current.invalidate();
    }
  }, [enabled, loadPilot]);

  useEffect(() => {
    if (!enabled || selectedRunId === null) return;
    const requestId = detailGuard.current.begin();
    setDetailStatus("loading");
    setDetailError(null);
    setDetail((current) => (current?.runId === selectedRunId ? current : null));
    void repository.loadRun(selectedRunId)
      .then((nextDetail) => {
        if (!detailGuard.current.isLatest(requestId)) return;
        setDetail(nextDetail);
        setDetailStatus("loaded");
      })
      .catch((loadError) => {
        if (!detailGuard.current.isLatest(requestId)) return;
        setDetail(null);
        setDetailStatus("error");
        setDetailError(loadError instanceof Error ? loadError.message : "The selected LLM run could not be loaded.");
      });
  }, [enabled, repository, selectedRunId]);

  return {
    payload,
    detail,
    selectedRunId,
    status,
    detailStatus,
    error,
    detailError,
    selectRun: setSelectedRunId,
    selectPilot: setRequestedPilot,
    reload: loadPilot,
  };
}
