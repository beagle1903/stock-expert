import { openCloseArmParts } from "../data/openCloseViewModel.mjs";
import type { OpenCloseSummary } from "../domain/openClose";

/** Issue #50: a pilot arm's Yahoo open-to-close line. Only the value takes a sign
 * colour; the gap is an attribution term and stays neutral. */
export function OpenCloseArmLine({ summary }: { summary: OpenCloseSummary | null | undefined }) {
  const parts = openCloseArmParts(summary);
  if (!parts.captured) {
    return <small className="open-close-inline neutral" title={parts.detail}>{parts.label}</small>;
  }
  return (
    <small className="open-close-inline" title={parts.detail}>
      {parts.label} <span className={`open-close-value ${parts.valueTone}`}>{parts.valueText}</span>
      {parts.coverageText}
      <span className="open-close-gap neutral">{parts.gapText}</span>
    </small>
  );
}
