// Issue #50: the secondary open-to-close figure next to the primary return.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

import { openCloseArmParts, openCloseArmText, openCloseSummaryDisplay, pickOpenCloseDisplay } from "../src/data/openCloseViewModel.mjs";

const captured = (returnPct, gapContribution) => ({
  status: "captured",
  basis: "open_to_close",
  source: "bist_datastore",
  sourceSnapshotId: 300,
  openPrice: 10,
  closePrice: 10 * (1 + returnPct),
  returnPct,
  gapContribution,
});
const notCaptured = {
  status: "not_captured",
  basis: "open_to_close",
  source: null,
  sourceSnapshotId: null,
  openPrice: null,
  closePrice: null,
  returnPct: null,
  gapContribution: null,
};

test("pick display shows open-to-close and gap, or not captured", () => {
  assert.deepEqual(pickOpenCloseDisplay(captured(0.02, 0.035)), {
    captured: true,
    text: "+2.00%",
    sourceText: "DataStore",
    tone: "positive",
    gapText: "+3.50%",
  });
  assert.equal(pickOpenCloseDisplay(captured(-0.01, -0.005)).tone, "negative");
  for (const missing of [notCaptured, undefined, null]) {
    const display = pickOpenCloseDisplay(missing);
    assert.equal(display.captured, false);
    assert.equal(display.text, "Not captured");
    assert.equal(display.gapText, "—");
  }
});

test("arm text shows partial coverage visibly and never reads not captured as zero", () => {
  const base = { basis: "open_to_close", source: "bist_datastore", primaryAverageReturn: 0.03, gapContribution: 0.02 };
  assert.equal(
    openCloseArmText({ ...base, status: "partial", capturedCount: 2, pickCount: 5, averageReturn: 0.01 }),
    "O→C (DataStore) +1.00% (2 of 5 picks) · gap +2.00%",
  );
  assert.equal(
    openCloseArmText({ ...base, status: "captured", capturedCount: 5, pickCount: 5, averageReturn: 0.01 }),
    "O→C (DataStore) +1.00% · gap +2.00%",
  );
  assert.equal(openCloseArmText(undefined), "O→C: not captured");
});

test("summary display names coverage, the like-for-like primary, and the gap", () => {
  const display = openCloseSummaryDisplay({
    status: "partial",
    basis: "open_to_close",
    source: "bist_datastore",
    capturedCount: 2,
    pickCount: 3,
    averageReturn: 0.01,
    primaryAverageReturn: 0.03,
    gapContribution: 0.02,
  });
  assert.equal(display.text, "+1.00%");
  assert.equal(display.partial, true);
  // Partial coverage is visible text, not hover-only.
  assert.equal(display.coverageText, "2 of 3 picks");
  assert.equal(display.gapText, "+2.00%");
  assert.match(display.detail, /2 of 3 picks/);
  assert.match(display.detail, /primary \+3\.00%/);
  assert.match(display.detail, /^Borsa İstanbul DataStore open to close/);
  // Older API responses without the field read as not captured, never as zero.
  for (const missing of [undefined, { status: "not_captured", averageReturn: null }]) {
    const none = openCloseSummaryDisplay(missing);
    assert.equal(none.captured, false);
    assert.equal(none.text, "Not captured");
  }
});

test("the summary names the source that supplied the bars", () => {
  const base = { status: "captured", basis: "open_to_close", capturedCount: 2, pickCount: 2, averageReturn: 0.01, primaryAverageReturn: 0.03, gapContribution: 0.02 };
  assert.match(openCloseSummaryDisplay({ ...base, source: "yahoo_ohlcv" }).detail, /^Yahoo open to close/);
  assert.match(openCloseSummaryDisplay({ ...base, source: "bist_datastore+yahoo_ohlcv" }).detail, /^Borsa İstanbul DataStore and Yahoo open to close/);
  assert.match(openCloseSummaryDisplay({ ...base, source: "new_source" }).detail, /^new_source open to close/);
});

let server;
before(async () => {
  server = await createServer({
    root: fileURLToPath(new URL("..", import.meta.url)),
    configFile: false,
    logLevel: "silent",
    appType: "custom",
    server: { middlewareMode: true, hmr: false, watch: null },
  });
});
after(async () => {
  await server?.close();
});

test("review panel shows both bases for each pick", async () => {
  const { ReviewPanel } = await server.ssrLoadModule("/src/components/ReviewPanel.tsx");
  const review = {
    id: 140,
    signalDate: "2026-12-10",
    reviewDate: "2026-12-11",
    averageReturn: 0.03,
    winRate: 0.5,
    wins: 1,
    pickCount: 2,
    minimumWinReturn: 0.04,
    outcomes: [
      { ticker: "AAA", returnPct: 0.05, won: true, openToClose: captured(0.02, 0.03) },
      { ticker: "BBB", returnPct: 0.01, won: false, openToClose: notCaptured },
    ],
    openToClose: {
      status: "partial",
      basis: "open_to_close",
      source: "bist_datastore",
      capturedCount: 1,
      pickCount: 2,
      averageReturn: 0.02,
      primaryAverageReturn: 0.05,
      gapContribution: 0.03,
    },
    missedMoversStatus: "not_captured",
    missedMovers: [],
  };
  const html = renderToStaticMarkup(createElement(ReviewPanel, { review }));
  assert.match(html, /Open to close/);
  assert.match(html, /Borsa İstanbul DataStore open to close on 1 of 2 picks/);
  assert.doesNotMatch(html, /Yahoo/);
  // Each captured pick names its own source; a pick without a figure names none.
  assert.equal(html.match(/<small class="neutral"> DataStore<\/small>/g).length, 1);
  assert.match(html, />Gap</);
  assert.match(html, /\+5\.00%.*\+2\.00%.*\+3\.00%/s);
  assert.match(html, /Not captured/);
  assert.match(html, /\(1 of 2 picks\)/);
  assert.match(html, /table-scroll/);
  // A legacy payload without the field still renders, as not captured.
  const legacy = renderToStaticMarkup(
    createElement(ReviewPanel, { review: { ...review, openToClose: undefined, outcomes: [{ ticker: "AAA", returnPct: 0.05, won: true }] } }),
  );
  assert.match(legacy, /Not captured/);
});

const armSummary = (averageReturn, gapContribution) => ({
  status: "partial",
  basis: "open_to_close",
  source: "bist_datastore",
  capturedCount: 2,
  pickCount: 5,
  averageReturn,
  primaryAverageReturn: averageReturn + gapContribution,
  gapContribution,
});

test("arm parts tone only the open-to-close value; the gap stays neutral", () => {
  const up = openCloseArmParts(armSummary(0.0025, 0.0072));
  assert.equal(up.valueText, "+0.25%");
  assert.equal(up.valueTone, "positive");
  assert.equal(up.coverageText, " (2 of 5 picks)");
  assert.equal(up.gapText, " · gap +0.72%");
  assert.equal(up.gapTone, "neutral");
  assert.equal(openCloseArmParts(armSummary(-0.01, -0.02)).valueTone, "negative");
  assert.equal(openCloseArmParts(undefined).label, "O→C: not captured");
});

function assertNeutralGap(html) {
  // The source is visible text, not only a tooltip.
  assert.match(html, />O→C \(DataStore\) </);
  assert.match(html, /<span class="open-close-value positive">\+0\.25%<\/span>/);
  assert.match(html, /<span class="open-close-gap neutral"> · gap \+0\.72%<\/span>/);
  // The whole line no longer carries the value's sign colour.
  assert.doesNotMatch(html, /open-close-inline (positive|negative)/);
}

test("pilot comparison cards and Strategy Lab session rows keep the gap neutral", async () => {
  const arm = (strategy) => ({
    strategy,
    pickCount: 5,
    evaluatedCount: 5,
    wins: 1,
    averageReturn: 0.0097,
    isComplete: true,
    openToClose: armSummary(0.0025, 0.0072),
  });
  const { OpenCloseArmLine } = await server.ssrLoadModule("/src/components/OpenCloseArmLine.tsx");
  assertNeutralGap(renderToStaticMarkup(createElement(OpenCloseArmLine, { summary: arm("bucketed").openToClose })));
  assert.match(
    renderToStaticMarkup(createElement(OpenCloseArmLine, { summary: undefined })),
    /<small class="open-close-inline neutral"[^>]*>O→C: not captured<\/small>/,
  );

  const { PilotSessionTable } = await server.ssrLoadModule("/src/components/StrategyLabPanels.tsx");
  const evidence = {
    comparison: {
      sessions: [
        { signalSnapshotId: 190, signalDate: "2026-12-17", reviewDate: "2026-12-18", pairStatus: "complete", scoreRanked: arm("score_ranked"), bucketed: arm("bucketed") },
      ],
    },
  };
  assertNeutralGap(renderToStaticMarkup(createElement(PilotSessionTable, { evidence })));
});
