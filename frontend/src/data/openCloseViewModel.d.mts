import type { OpenCloseSummary, PickOpenClose } from "../domain/openClose";

export interface PickOpenCloseDisplay {
  captured: boolean;
  text: string;
  tone: "positive" | "negative" | "neutral";
  gapText: string;
  gapTone: "positive" | "negative" | "neutral";
}
export function pickOpenCloseDisplay(item: PickOpenClose | null | undefined): PickOpenCloseDisplay;
export function openCloseSummaryDisplay(summary: OpenCloseSummary | null | undefined): {
  captured: boolean;
  text: string;
  tone: "positive" | "negative" | "neutral";
  gapText: string;
  detail: string;
};
