import type { SessionCoverage } from "../domain/sessionCoverage";

interface SessionCoverageResponse {
  coverage?: SessionCoverage;
  error?: string;
}

export interface SessionCoverageRepository {
  loadCoverage(): Promise<SessionCoverage>;
}

export const sessionCoverageRepository: SessionCoverageRepository = {
  async loadCoverage() {
    const response = await fetch("/api/coverage");
    const payload = await response.json().catch(() => ({})) as SessionCoverageResponse;
    if (!response.ok) {
      throw new Error(payload.error ?? `Request failed with status ${response.status}.`);
    }
    if (!payload.coverage) {
      throw new Error("Session coverage was not returned by the local API.");
    }
    return payload.coverage;
  },
};
