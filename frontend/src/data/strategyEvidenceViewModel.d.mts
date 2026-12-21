import type { EvidenceWindow, FactorEvidence, FactorEvidenceField, StrategyEvidence, StrategySummary, EvidenceMetricSummary, UniverseBenchmark, UniverseGuardrail } from "../domain/strategyEvidence";
import type { ViewKey } from "../domain/dashboard";

export const evidenceWindowOptions: EvidenceWindow[];
export interface LatestRequestGuard {
  begin(): number;
  isLatest(requestId: number): boolean;
  invalidate(): void;
}
export function createLatestRequestGuard(): LatestRequestGuard;
export function appContentMode(
  activeView: ViewKey,
  hasDashboardData: boolean,
): "strategy_lab" | "snapshot_history" | "llm_pilot" | "dashboard" | "dashboard_unavailable";
export function evidenceDisplayState(evidence: StrategyEvidence | null): {
  kind: "empty" | "partial" | "complete";
  notices: string[];
};
export function windowSessionLabel(evidence: StrategyEvidence | null): string | null;
export function findStrategySummary(
  evidence: StrategyEvidence | null,
  strategy: "score_ranked" | "bucketed",
): StrategySummary | null;
export function findEvidencePattern(
  evidence: StrategyEvidence | null,
  pattern: string,
): (EvidenceMetricSummary & { pattern: string }) | null;
export function universeBenchmarkNotice(benchmark: UniverseBenchmark | null | undefined): string | null;
export function guardrailDisplay(guardrail: UniverseGuardrail | null | undefined): {
  tone: "pending" | "pass" | "flag";
  title: string;
  detail: string;
};
export function beatingUniverseLabel(benchmark: UniverseBenchmark | null | undefined): string;
export function factorCoverageLabel(factor: FactorEvidence | null | undefined): string;
export const FACTOR_T_STAT_MARK: number;
export function factorIcStrength(row: Pick<FactorEvidenceField, "tStat">): "undefined" | "notable" | "noise";
