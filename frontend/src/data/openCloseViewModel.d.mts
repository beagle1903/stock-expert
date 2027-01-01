import type { OpenCloseSummary, PickOpenClose } from "../domain/openClose";

type Tone = "positive" | "negative" | "neutral";

export function pickOpenCloseDisplay(item: PickOpenClose | null | undefined): {
  captured: boolean;
  text: string;
  sourceText: string | null;
  tone: Tone;
  gapText: string;
};
export function openCloseSummaryDisplay(summary: OpenCloseSummary | null | undefined): {
  captured: boolean;
  partial: boolean;
  text: string;
  coverageText: string | null;
  tone: Tone;
  gapText: string;
  detail: string;
};
export function openCloseArmParts(summary: OpenCloseSummary | null | undefined): {
  captured: boolean;
  label: string;
  valueText: string | null;
  valueTone: Tone;
  coverageText: string | null;
  gapText: string | null;
  gapTone: "neutral" | null;
  detail: string;
};
export function openCloseArmText(summary: OpenCloseSummary | null | undefined): string;
