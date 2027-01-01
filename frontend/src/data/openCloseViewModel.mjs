// Issue #50: the secondary open-to-close figure shown next to the primary
// previous-close-to-close return. A missing field (older API) reads as not captured.
// The gap is an attribution term (primary minus open-to-close), so it is shown in
// a neutral tone, never as a win or loss.

const SOURCE_NAMES = { bist_datastore: "Borsa İstanbul DataStore", yahoo_ohlcv: "Yahoo" };
// Short enough to stay visible beside each value, so the source is never hover-only.
const SHORT_SOURCE_NAMES = { bist_datastore: "DataStore", yahoo_ohlcv: "Yahoo" };

function sourceName(source, names = SOURCE_NAMES) {
  return (source ?? "unknown source").split("+").map((label) => names[label] ?? label).join(" and ");
}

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
    return { captured: false, text: "Not captured", sourceText: null, tone: "neutral", gapText: "—" };
  }
  return {
    captured: true,
    text: signedPercent(item.returnPct),
    sourceText: sourceName(item.source, SHORT_SOURCE_NAMES),
    tone: tone(item.returnPct),
    gapText: item.gapContribution === null ? "—" : signedPercent(item.gapContribution),
  };
}

export function openCloseSummaryDisplay(summary) {
  if (!summary || summary.status === "not_captured" || summary.averageReturn === null) {
    return {
      captured: false,
      partial: false,
      text: "Not captured",
      coverageText: null,
      tone: "neutral",
      gapText: "—",
      detail: "No open-to-close figure is captured for the review date.",
    };
  }
  const partial = summary.status === "partial";
  const coverage = `${summary.capturedCount} of ${summary.pickCount} picks`;
  const gap = summary.gapContribution === null ? "—" : signedPercent(summary.gapContribution);
  const primary = summary.primaryAverageReturn === null ? "—" : signedPercent(summary.primaryAverageReturn);
  return {
    captured: true,
    partial,
    text: signedPercent(summary.averageReturn),
    // Visible whenever coverage is partial, so a subset average never reads as the whole basket.
    coverageText: partial ? coverage : null,
    tone: tone(summary.averageReturn),
    gapText: gap,
    detail: `${sourceName(summary.source)} open to close on ${coverage}; primary ${primary} on the same picks, approximate gap ${gap}.`,
  };
}

/**
 * One short visible line for a pilot arm, in parts so only the open-to-close value takes
 * a sign colour; the gap stays neutral like the Reviews table Gap column.
 */
export function openCloseArmParts(summary) {
  const display = openCloseSummaryDisplay(summary);
  if (!display.captured) {
    return { captured: false, label: "O→C: not captured", valueText: null, valueTone: "neutral", coverageText: null, gapText: null, gapTone: null, detail: display.detail };
  }
  return {
    captured: true,
    label: `O→C (${sourceName(summary.source, SHORT_SOURCE_NAMES)})`,
    valueText: display.text,
    valueTone: display.tone,
    coverageText: display.coverageText ? ` (${display.coverageText})` : null,
    gapText: ` · gap ${display.gapText}`,
    gapTone: "neutral",
    detail: display.detail,
  };
}

/** The same line as plain text. */
export function openCloseArmText(summary) {
  const parts = openCloseArmParts(summary);
  if (!parts.captured) return parts.label;
  return `${parts.label} ${parts.valueText}${parts.coverageText ?? ""}${parts.gapText}`;
}
