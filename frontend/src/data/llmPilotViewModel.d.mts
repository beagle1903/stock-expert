import type {
  LlmPairStatus,
  LlmPilotEvidence,
  LlmPilotArmSummary,
  LlmPilotPayload,
  LlmPilotSession,
  LlmPilotSummary,
  LlmRunDetail,
  LlmRunStatus,
} from "../domain/llmPilot";

export type LlmPilotDisplayState = "loading" | "error" | "empty" | "ready";
export type LlmStatusTone = "pending" | "complete" | "incomplete" | "unpaired" | "failed";

export const LLM_SHADOW_NOTICE: string;
export function llmPilotDisplayState(
  status: "idle" | "loading" | "loaded" | "error",
  payload: LlmPilotPayload | null,
): LlmPilotDisplayState;
export function pairStatusLabel(status: LlmPairStatus): string;
export function pairStatusTone(status: LlmPairStatus): LlmStatusTone;
export function runStatusLabel(status: LlmRunStatus): string;
export function runStatusTone(status: LlmRunStatus): LlmStatusTone;
export function signedPercent(value: number | null | undefined, digits?: number): string;
export function valueTone(value: number | null | undefined): "positive" | "negative" | "neutral";
export function armReturnLabel(arm: LlmPilotArmSummary | null): string;
export function resolveSelectedRunId(sessions: LlmPilotSession[], currentId: number | null): number | null;
export function runDetailForSelection(detail: LlmRunDetail | null, selectedId: number | null): LlmRunDetail | null;
export function pilotOptionLabel(pilot: LlmPilotSummary): string;
export function formatCost(costUsd: number | null): string;
export function formatTokens(promptTokens: number | null, completionTokens: number | null): string;
export function formatLatency(latencyMs: number | null): string;
export function wonLabel(won: boolean | null): string;
export function llmRunNotices(detail: LlmRunDetail | null): string[];
export const LLM_DETAIL_FIRST_QUERY: string;
export const LLM_PICK_CAPTION: string;
export interface DisplayMetric {
  text: string;
  tone: "positive" | "negative" | "neutral";
}
export interface PairedEvidenceDisplay {
  sessions: string;
  llmSessionWins: string;
  quantCompounded: DisplayMetric;
  llmCompounded: DisplayMetric;
  edge: DisplayMetric;
  incompleteSessions: string;
  unpairedSessions: string;
}
export function pairedEvidenceDisplay(evidence: LlmPilotEvidence | null): PairedEvidenceDisplay | null;
export function pickReturnLabel(returnPct: number | null, reviewDate: string | null): string;
