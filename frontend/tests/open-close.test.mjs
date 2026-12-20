// Issue #50: the secondary Yahoo open-to-close figure next to the primary return.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

import { openCloseArmText, openCloseSummaryDisplay, pickOpenCloseDisplay } from "../src/data/openCloseViewModel.mjs";

const captured = (returnPct, gapContribution) => ({
  status: "captured",
  basis: "yahoo_open_to_close",
  source: "yahoo_ohlcv",
  sourceSnapshotId: 300,
  openPrice: 10,
  closePrice: 10 * (1 + returnPct),
  returnPct,
  gapContribution,
});
const notCaptured = {
  status: "not_captured",
  basis: "yahoo_open_to_close",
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
  const base = { basis: "yahoo_open_to_close", source: "yahoo_ohlcv", primaryAverageReturn: 0.03, gapContribution: 0.02 };
  assert.equal(
    openCloseArmText({ ...base, status: "partial", capturedCount: 2, pickCount: 5, averageReturn: 0.01 }),
    "Yahoo O→C +1.00% (2 of 5 picks) · gap +2.00%",
  );
  assert.equal(
    openCloseArmText({ ...base, status: "captured", capturedCount: 5, pickCount: 5, averageReturn: 0.01 }),
    "Yahoo O→C +1.00% · gap +2.00%",
  );
  assert.equal(openCloseArmText(undefined), "Yahoo O→C: not captured");
});

test("summary display names coverage, the like-for-like primary, and the gap", () => {
  const display = openCloseSummaryDisplay({
    status: "partial",
    basis: "yahoo_open_to_close",
    source: "yahoo_ohlcv",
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
  // Older API responses without the field read as not captured, never as zero.
  for (const missing of [undefined, { status: "not_captured", averageReturn: null }]) {
    const none = openCloseSummaryDisplay(missing);
    assert.equal(none.captured, false);
    assert.equal(none.text, "Not captured");
  }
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
      basis: "yahoo_open_to_close",
      source: "yahoo_ohlcv",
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
  assert.match(html, /Open to close \(Yahoo\)/);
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
