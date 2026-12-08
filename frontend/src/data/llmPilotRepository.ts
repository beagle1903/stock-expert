import type { LlmPilotPayload, LlmRunDetail } from "../domain/llmPilot";

interface LlmPilotResponse {
  llmPilot?: LlmPilotPayload;
  error?: string;
}

interface LlmRunResponse {
  llmRun?: LlmRunDetail;
  error?: string;
}

export interface LlmPilotRepository {
  loadPilot(pilotName: string | null): Promise<LlmPilotPayload>;
  loadRun(runId: number): Promise<LlmRunDetail>;
}

export const llmPilotRepository: LlmPilotRepository = {
  async loadPilot(pilotName) {
    const query = pilotName ? `?pilot=${encodeURIComponent(pilotName)}` : "";
    const response = await fetch(`/api/llm-pilot${query}`);
    const payload = await response.json().catch(() => ({})) as LlmPilotResponse;
    if (!response.ok) {
      throw new Error(payload.error ?? `Request failed with status ${response.status}.`);
    }
    if (!payload.llmPilot) {
      throw new Error("LLM pilot evidence was not returned by the local API.");
    }
    return payload.llmPilot;
  },

  async loadRun(runId) {
    const response = await fetch(`/api/llm-pilot/runs/${runId}`);
    const payload = await response.json().catch(() => ({})) as LlmRunResponse;
    if (!response.ok) {
      throw new Error(payload.error ?? `Request failed with status ${response.status}.`);
    }
    if (!payload.llmRun) {
      throw new Error("The selected LLM run is no longer available.");
    }
    return payload.llmRun;
  },
};
