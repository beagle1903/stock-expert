import type { OpenCloseSummary, PickOpenClose } from "../domain/openClose";

type Tone = "positive" | "negative" | "neutral";

export function pickOpenCloseDisplay(item: PickOpenClose | null | undefined): {
  captured: boolean;
  text: string;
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
export function openCloseArmText(summary: OpenCloseSummary | null | undefined): string;
