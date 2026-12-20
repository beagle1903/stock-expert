// Issue #50: the secondary Yahoo open-to-close figure shown next to the primary
// previous-close-to-close return. A missing field (older API) reads as not captured.

function signedPercent(value) {
  return `${value > 0 ? "+" : ""}${(value * 100).toFixed(2)}%`;
}

function tone(value) {
  if (value > 0) return "positive";
  if (value < 0) return "negative";
  return "neutral";
}

export function pickOpenCloseDisplay(item) {
  if (!item || item.status !== "captured" || item.returnPct === null) {
    return { captured: false, text: "Not captured", tone: "neutral", gapText: "—", gapTone: "neutral" };
  }
  const gap = item.gapContribution;
  return {
    captured: true,
    text: signedPercent(item.returnPct),
    tone: tone(item.returnPct),
    gapText: gap === null ? "—" : signedPercent(gap),
    gapTone: gap === null ? "neutral" : tone(gap),
  };
}

export function openCloseSummaryDisplay(summary) {
  if (!summary || summary.status === "not_captured" || summary.averageReturn === null) {
    return {
      captured: false,
      text: "Not captured",
      tone: "neutral",
      gapText: "—",
      detail: "No Yahoo OHLCV bar dated the review date is stored for these picks.",
    };
  }
  const coverage = `${summary.capturedCount} of ${summary.pickCount} picks`;
  const gap = summary.gapContribution === null ? "—" : signedPercent(summary.gapContribution);
  const primary = summary.primaryAverageReturn === null ? "—" : signedPercent(summary.primaryAverageReturn);
  return {
    captured: true,
    text: signedPercent(summary.averageReturn),
    tone: tone(summary.averageReturn),
    gapText: gap,
    detail: `Yahoo open to close on ${coverage}; primary ${primary} on the same picks, gap ${gap}.`,
  };
}
