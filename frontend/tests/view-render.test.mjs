// Static render tests for the split views. Vite (already a dependency) loads
// the .tsx modules through its SSR loader and react-dom/server renders them,
// so no DOM or test-renderer dependency is needed.
import assert from "node:assert/strict";
import { after, before, test } from "node:test";
import { fileURLToPath } from "node:url";

import { createElement } from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { createServer } from "vite";

let server;
const load = (path) => server.ssrLoadModule(path);
const render = (component, props) => renderToStaticMarkup(createElement(component, props));
const noop = () => {};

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

function dashboard(overrides = {}) {
  return {
    signalDate: "2026-12-10",
    tradeDate: "2026-12-11",
    snapshot: { id: 180, importedAt: "2026-12-10 18:00", source: "daily_csv", status: "published" },
    picks: [],
    exposure: { universeCount: 600, advancerRatio: 0.5, pickCountCap: 5, policy: "normal" },
    review: null,
    reviewHistory: [],
    runSteps: [],
    signalWindow: null,
    ...overrides,
  };
}

test("boot error is distinct from loading and from an empty basket", async () => {
  const { StatusView } = await load("/src/components/StatusView.tsx");
  const error = render(StatusView, { kind: "error", message: "API offline", onRetry: noop });
  const loading = render(StatusView, { kind: "loading", onRetry: noop });
  const empty = render(StatusView, { kind: "empty", onRetry: noop });

  assert.match(error, /role="alert"/);
  assert.match(error, /Persisted evidence could not be loaded/);
  assert.match(error, /API offline/);
  assert.doesNotMatch(error, /No persisted ideas/);

  assert.match(loading, /Loading persisted evidence/);
  assert.doesNotMatch(loading, /role="alert"/);

  assert.match(empty, /No persisted ideas for this signal date/);
  assert.doesNotMatch(empty, /could not be loaded/);
});

test("Today's Picks shows the empty-basket state without a selected pick", async () => {
  const { PicksView } = await load("/src/views/PicksView.tsx");
  const html = render(PicksView, {
    data: dashboard(),
    selectedPick: null,
    onSelect: noop,
    onOpenDiagnostics: noop,
    onRetry: noop,
  });
  assert.match(html, /No persisted ideas for this signal date/);
});

test("Reviews shows its loading state and a missing linked review", async () => {
  const { ReviewsView } = await load("/src/views/ReviewsView.tsx");
  const html = render(ReviewsView, {
    reviews: [],
    selectedReview: null,
    selectedPlayback: null,
    selectedReviewId: null,
    loading: true,
    error: null,
    missingLinkedId: 7,
    onSelect: noop,
  });
  assert.match(html, /Loading persisted review details/);
  assert.match(html, /Review #7 from the link is not in the persisted review history/);
});

test("Snapshots shows a missing linked snapshot and its loading state", async () => {
  const { SnapshotsView } = await load("/src/views/SnapshotsView.tsx");
  const html = render(SnapshotsView, {
    snapshots: [],
    selectedDetail: null,
    selectedId: null,
    historyStatus: "loading",
    detailStatus: "idle",
    historyError: null,
    detailError: null,
    missingLinkedId: 9,
    onSelect: noop,
    onRetry: noop,
  });
  assert.match(html, /Snapshot #9 from the link is not a published snapshot/);
  assert.match(html, /Loading published snapshots/);
});

test("Snapshots without a linked id shows no link notice", async () => {
  const { SnapshotsView } = await load("/src/views/SnapshotsView.tsx");
  const html = render(SnapshotsView, {
    snapshots: [],
    selectedDetail: null,
    selectedId: null,
    historyStatus: "loaded",
    detailStatus: "idle",
    historyError: null,
    detailError: null,
    onSelect: noop,
    onRetry: noop,
  });
  assert.doesNotMatch(html, /from the link/);
  assert.match(html, /No published snapshots are available yet/);
});

// Collects every element of a rendered tree whose type matches, so tests can
// inspect the keys React would reconcile. Server rendering does not report
// duplicate keys, so the keys are checked on the element tree directly.
function findElements(node, type, found = []) {
  if (Array.isArray(node)) {
    node.forEach((child) => findElements(child, type, found));
  } else if (node && typeof node === "object" && node.props) {
    if (node.type === type) found.push(node);
    findElements(node.props.children, type, found);
  }
  return found;
}

test("Snapshot mapping failures render every stored row, repeats included, with unique keys", async () => {
  const { SnapshotDetailPanel } = await load("/src/components/SnapshotPanels.tsx");
  const mappingFailures = ["Türkiye İş Bankası", "Albaraka Portföy GYO", "Türkiye İş Bankası", "Albaraka Portföy GYO"];
  const props = {
    detail: {
      id: 187,
      snapshotDate: "2026-12-10",
      importedAt: "2026-12-10 18:00",
      source: "daily_csv",
      sourceDir: "data/live",
      provenanceStatus: "captured",
      publicationResult: "published",
      rowsRead: 600,
      distinctTickers: 598,
      skippedUnmappedCount: 4,
      skippedMalformedCount: 0,
      tickerCoverage: 0.99,
      unmappedTruncated: false,
      marketDate: "2026-12-10",
      skippedStaleCount: 0,
      marketDateOverride: false,
      mappingFailures,
      decimalSeparator: ",",
      priceBasis: "close",
      sourceFiles: ["a.csv"],
      comparison: { status: "unavailable", priorSnapshotId: null, coverageRegression: false, mappingFailureIncrease: false, deltas: null },
    },
    selectedId: 187,
    loading: false,
    error: null,
  };

  const errors = [];
  const originalError = console.error;
  console.error = (...args) => errors.push(args.join(" "));
  let html;
  try {
    html = render(SnapshotDetailPanel, props);
  } finally {
    console.error = originalError;
  }
  assert.deepEqual(errors.filter((message) => /same key|unique "key"/.test(message)), []);

  const list = html.match(/<ul class="snapshot-mapping-list">(.*?)<\/ul>/)[1];
  assert.deepEqual([...list.matchAll(/<li>(.*?)<\/li>/g)].map((match) => match[1]), mappingFailures);

  const items = findElements(SnapshotDetailPanel(props), "li");
  const keys = items.map((item) => item.key);
  assert.equal(items.length, mappingFailures.length);
  assert.equal(new Set(keys).size, keys.length);
});

async function snapshotDetailRows(overrides) {
  const { SnapshotDetailPanel } = await load("/src/components/SnapshotPanels.tsx");
  const html = render(SnapshotDetailPanel, {
    detail: {
      id: 187,
      snapshotDate: "2026-12-11",
      importedAt: "2026-12-11 18:00",
      source: "daily_csv",
      sourceDir: "data/live",
      provenanceStatus: "captured",
      publicationResult: "published",
      rowsRead: 600,
      distinctTickers: 598,
      skippedUnmappedCount: 0,
      skippedMalformedCount: 0,
      tickerCoverage: 0.99,
      unmappedTruncated: false,
      marketDate: "2026-12-10",
      skippedStaleCount: 0,
      marketDateOverride: false,
      mappingFailures: [],
      decimalSeparator: ",",
      priceBasis: "close",
      sourceFiles: ["a.csv"],
      comparison: { status: "unavailable", priorSnapshotId: null, coverageRegression: false, mappingFailureIncrease: false, deltas: null },
      ...overrides,
    },
    selectedId: 187,
    loading: false,
    error: null,
  });
  const list = html.match(/<dl class="compact-list">(.*?)<\/dl>/)[1];
  return [...list.matchAll(/<dt>(.*?)<\/dt><dd>(.*?)<\/dd>/g)].slice(0, 4).map((match) => [match[1], match[2]]);
}

test("Snapshot details show recorded market date, stale count, and override", async () => {
  assert.deepEqual(await snapshotDetailRows({}), [
    ["Snapshot date", "11 Dec 2026"],
    ["Market date", "10 Dec 2026"],
    ["Stale rows skipped", "0"],
    ["Market-date override", "No"],
  ]);
  assert.deepEqual((await snapshotDetailRows({ skippedStaleCount: 3, marketDateOverride: true })).slice(2), [
    ["Stale rows skipped", "3"],
    ["Market-date override", "Yes"],
  ]);
});

test("Snapshot details mark unrecorded market-date fields as not recorded", async () => {
  const unrecorded = { marketDate: null, skippedStaleCount: null, marketDateOverride: null };
  for (const provenanceStatus of ["captured", "not_captured"]) {
    assert.deepEqual((await snapshotDetailRows({ ...unrecorded, provenanceStatus })).slice(1), [
      ["Market date", "not recorded"],
      ["Stale rows skipped", "not recorded"],
      ["Market-date override", "not recorded"],
    ]);
  }
});
