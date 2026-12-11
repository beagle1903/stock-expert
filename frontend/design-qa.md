# Design QA

## Routine Launcher Extension

- Source visual truth: `output/playwright/routine-launcher-before.png` at 1440 × 1024, using the existing Data & Runs screen as the component-language target.
- Browser implementation: `output/playwright/routine-launcher-desktop-v1.png` at 1440 × 1024 in the missing-input state.
- Combined comparison: `output/playwright/routine-feature-comparison.png`.
- Success evidence: `output/playwright/routine-launcher-success-desktop.png` and `output/playwright/routine-launcher-success-mobile-result.png`.
- The extension retains the original near-black surfaces, compact Roboto Condensed hierarchy, square-radius panels, Phosphor icons, indigo actions, and semantic teal/amber/rose states.
- Full-view comparison shows the launcher establishes the intended primary hierarchy without changing sidebar, header, or supporting-card proportions.
- Focused form/state review confirms date control, resolved route, four-file readiness, blocking warning, two-step confirmation, disabled/running/success states, and persisted IDs remain readable and aligned.
- Mobile verification at 390 × 844 has no document-level horizontal overflow; the form, files, messages, result, and actions collapse to one column.
- Primary interactions tested: weekend resolution, half-holiday policy, missing-input block, ready inputs, confirmation checkbox, real isolated routine execution, success result, retry, and responsive navigation.
- Browser console: zero app errors and zero warnings.
- No actionable P0, P1, or P2 findings. The first combined comparison passed without a visual fix iteration.

## Comparison Target

- Source visual truth: `C:\Users\burha\.codex\generated_images\019f6f60-7ae1-7501-b3d0-faa2dfd143ff\exec-943dd388-774f-47eb-9418-402034840676.png`
- Browser implementation: `output/playwright/evidence-console-desktop-v3.png`
- Full and focused comparison: `output/playwright/design-comparison-v2.png`
- Viewport: 1440 × 1024 desktop
- Historical comparison state (2026-07 visual pass): dark theme, Today's Picks active, sample ticker AKSEN, Snapshot #100. That fixture is no longer the live UI.

## Evidence Reviewed

- Full-view comparison confirms the sidebar, date route, three-pane grid, review rail, and run timeline preserve the source hierarchy and proportions.
- Focused comparison confirms navigation icon treatment, selected pick anatomy, score/value alignment, tags, evidence labels, borders, and semantic colors.
- Responsive captures: `output/playwright/evidence-console-tablet-v3.png` at 834 × 1194 and `output/playwright/evidence-console-mobile-final.png` at 390 × 844.
- Browser console: zero errors and zero warnings after favicon correction.

## Findings

- No remaining P0, P1, or P2 findings.
- P3: browser font antialiasing is slightly crisper than the generated raster source. Roboto Condensed weights and hierarchy otherwise match the intended compact workstation character.

## Required Fidelity Surfaces

- Fonts and typography: Roboto Condensed, tabular numerals, and 400–600 weights preserve the compact hierarchy without clipping.
- Spacing and layout: desktop grid, panel gaps, row density, timeline, and tablet/mobile reflow match the source intent.
- Colors and tokens: near-black blue surfaces, indigo selection, teal observed wins, rose losses, and amber risk labels retain accessible contrast.
- Image and asset fidelity: the target contains no raster content; matching Phosphor outline icons replace no custom imagery or inline SVGs.
- Copy and content: all dates, pick values, review outcomes, freshness labels, and price-basis language match the approved source data.

## Interaction And Accessibility Checks

- Pick selection updates evidence values.
- Primary CTA opens diagnostics with the selected ticker preserved.
- Overview, picks, reviews, diagnostics, and data/run navigation are keyboard-reachable buttons.
- Dashboard loading failures retain a retry path; routine readiness, running, success, and failure states remain operational.
- Visible focus rings, reduced-motion handling, semantic regions, listbox selection, and alert status are present.
- No document-level horizontal overflow at 390 or 834 pixels.

## Comparison History

1. Initial pass found a P1 loading-preview trap, P2 tablet signal/trade clipping, and P2 visible mobile navigation scrollbar.
2. Added an exit action to loading state, hid the scrollbar while preserving scroll access, and reflowed the tablet header.
3. Post-fix tablet/mobile captures show complete dates, reachable navigation, and no page overflow.
4. Final pass refined heading/ticker weights; `design-comparison-v2.png` shows no actionable P0/P1/P2 drift.
5. Removed the UI-only Presentation states panel after it proved unnecessary for normal operation.

## Implementation Checklist

- [x] Selected source recreated at desktop viewport
- [x] Core interactions operational
- [x] Dashboard loading/retry and routine operation states remain available
- [x] Tablet and mobile layouts verified
- [x] Console errors checked
- [x] Full and focused visual comparison completed

## Follow-up Polish

- Revisit optical font weight only if a future brand typeface is selected.

## Live-evidence honesty QA

Production panels read persisted loopback APIs. Do not treat the 2026-07
Snapshot #100 / AKSEN comparison as the current data source.

- API-down Retry must not say "No persisted ideas for this signal date"; it
  must use the distinct "Persisted evidence could not be loaded" heading.
- Empty basket (successful load, no selected pick) still uses the empty-ideas
  copy.
- Reviews `not_captured` missed movers keep the unchanged-legacy explanation.
- Snapshots `not_captured` provenance stays labeled, not backfilled.
- Strategy Lab empty/partial notices remain for missing reviews, incomplete
  pairs, and unavailable snapshots.
- Selected pick is the first loaded ticker, not a hardcoded AKSEN default.
- Narrow 820px snapshot/review and 760px pick evidence still scroll the
  selected detail into view.

final result: passed

## LLM Pilot (issue #66 step 4)

- `?view=llm` places run detail before the session history up to 1180px,
  not 820px: at 834px the side-by-side history column was too narrow. The
  breakpoint lives in `styles.css` and `LLM_DETAIL_FIRST_QUERY`
  (`llmPilotViewModel.mjs`); a frontend test keeps them in sync.
- Seven nav items exceed short desktop viewports, so the sidebar scrolls
  vertically and compacts items below 820px of height; check that Data &
  Runs is reachable at 1440x700 and 1366x650.
- Session history uses `aria-current` row buttons like Reviews and
  Snapshots.

## Split views and linkable selection (issue #54)

- `App.tsx` was split into `src/views/*` and `src/components/*` with the
  markup and class names moved verbatim; no styling changed.
- Checked in the browser pane against a copy of the main database:
  `?view=reviews&review=139` and `?view=snapshots&snapshot=185` reopen that
  row; Newer/Older, history rows, and nav clicks rewrite the URL; an unknown
  id (`review=99999`, `snapshot=99999`) shows the newest row plus an amber
  notice naming the missing id; `?view=overview&review=139` drops `review`.
- React StrictMode loads the dashboard twice in dev, so a linked id must
  survive repeated loads; it is cleared only when the operator picks a row.

final result: passed
