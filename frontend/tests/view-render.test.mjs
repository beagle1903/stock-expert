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
