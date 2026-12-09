import { useCallback, useEffect, useRef, useState } from "react";
import type { SessionCoverageRepository } from "../data/sessionCoverageRepository";
import { createLatestRequestGuard } from "../data/strategyEvidenceViewModel.mjs";
import type { SessionCoverage } from "../domain/sessionCoverage";

type LoadStatus = "idle" | "loading" | "loaded" | "error";

export function useSessionCoverage(
  repository: SessionCoverageRepository,
  enabled: boolean,
) {
  const [coverage, setCoverage] = useState<SessionCoverage | null>(null);
  const [status, setStatus] = useState<LoadStatus>("idle");
  const [error, setError] = useState<string | null>(null);
  const guard = useRef(createLatestRequestGuard());

  const load = useCallback(async () => {
    const requestId = guard.current.begin();
    setStatus("loading");
    setError(null);
    try {
      const nextCoverage = await repository.loadCoverage();
      if (!guard.current.isLatest(requestId)) return;
      setCoverage(nextCoverage);
      setStatus("loaded");
    } catch (loadError) {
      if (!guard.current.isLatest(requestId)) return;
      setStatus("error");
      setError(loadError instanceof Error ? loadError.message : "Session coverage could not be loaded.");
    }
  }, [repository]);

  useEffect(() => {
    if (enabled) {
      void load();
    } else {
      guard.current.invalidate();
    }
  }, [enabled, load]);

  return { coverage, status, error, reload: load };
}
