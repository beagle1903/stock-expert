"""Secondary open-to-close return from optional opening-price bars (GitHub issue #50).

The strategy buys at the open and sells at the close, but ``fiyat.csv`` has no
opening price: the stored ``open_price`` is the previous close, so every primary
review return runs previous close to close and carries the overnight gap. This
module checks a bar before it is captured (#121) and *presents* the secondary
figure stored in ``open_close_returns`` next to the primary one. It never feeds ranking, selection, pilot decisions, or
any primary review figure.

Gap contribution = primary return - open-to-close return. The two figures use
different sources (Investing.com close vs the bar's open/close), so the difference is
labeled as an approximation of the overnight gap, not an exact decomposition.
"""

from __future__ import annotations

from typing import Any, Iterable, NamedTuple

OPEN_CLOSE_BASIS = "open_to_close"

# Tolerances for checking a bar against the stored review price (#121), measured on
# the live database: on sessions whose stored closes were final, 99.3% matched the
# next session's previous close within 0.05% and 99.6% within 0.5%, so 0.5% leaves
# room for rounding and no more. The return check has no price level to lean on, so
# it is tighter: 0.25% still covers a one-kurus rounding of a split-adjusted price.
CLOSE_MATCH_TOLERANCE = 0.005
RETURN_MATCH_TOLERANCE = 0.0025


class BarCheck(NamedTuple):
    status: str  # close_match, return_match, disagrees, no_stored_price
    price_ratio: float | None  # bar close / stored close

    @property
    def agrees(self) -> bool:
        return self.status in {"close_match", "return_match"}


def check_open_close_bar(
    stored_previous_close: float | None,
    stored_close: float | None,
    bar_close: float,
    bar_previous_close: float | None,
) -> BarCheck:
    """Does a bar describe the same session as the stored review price?

    Either its close matches the stored close, or, when a later split or dividend
    has rescaled the source's history, its daily return matches: one factor applies
    to both closes, and it also cancels out of the open-to-close return. Splits and
    dividends lower old prices, so a bar above the stored close never passes on its
    return alone (an unchanged price on a flat day would); the rare reverse split is
    refused too. Only the close can be checked; no stored figure says what the open was.
    """
    if not stored_previous_close or not stored_close:
        return BarCheck("no_stored_price", None)
    ratio = bar_close / stored_close
    if abs(ratio - 1.0) <= CLOSE_MATCH_TOLERANCE:
        return BarCheck("close_match", ratio)
    if bar_previous_close and ratio < 1.0:
        growth_ratio = (bar_close / bar_previous_close) / (stored_close / stored_previous_close)
        if abs(growth_ratio - 1.0) <= RETURN_MATCH_TOLERANCE:
            return BarCheck("return_match", ratio)
    return BarCheck("disagrees", ratio)


def open_close_return(open_price: float, close_price: float) -> float:
    if open_price <= 0:
        raise ValueError("open price must be positive")
    return round((close_price - open_price) / open_price, 6)


def gap_contribution(primary_return: float, open_close: float) -> float:
    return round(primary_return - open_close, 6)


def _value(row: Any, key: str) -> Any:
    if row is None:
        return None
    try:
        return row[key]
    except (KeyError, IndexError, TypeError):
        return None


def pick_open_close(primary_return: float | None, row: Any) -> dict[str, Any]:
    """One pick's secondary figure. ``row`` carries ``otc_return_pct``,
    ``otc_open_price``, ``otc_close_price``, ``otc_source_label`` and
    ``otc_source_snapshot_id`` (NULL when nothing was captured)."""
    otc_return = _value(row, "otc_return_pct")
    if otc_return is None:
        return {
            "status": "not_captured",
            "basis": OPEN_CLOSE_BASIS,
            "source": None,
            "sourceSnapshotId": None,
            "openPrice": None,
            "closePrice": None,
            "returnPct": None,
            "gapContribution": None,
        }
    otc = float(otc_return)
    return {
        "status": "captured",
        "basis": OPEN_CLOSE_BASIS,
        "source": str(_value(row, "otc_source_label")),
        "sourceSnapshotId": int(_value(row, "otc_source_snapshot_id")),
        "openPrice": float(_value(row, "otc_open_price")),
        "closePrice": float(_value(row, "otc_close_price")),
        "returnPct": otc,
        "gapContribution": gap_contribution(float(primary_return), otc) if primary_return is not None else None,
    }


def open_close_summary(picks: Iterable[tuple[float, dict[str, Any]]]) -> dict[str, Any]:
    """Basket-level secondary figure over (primary return, pick_open_close) pairs.

    Averages cover captured picks only, and the primary average is taken over the
    same captured picks so the gap compares like with like. ``partial`` when only
    some primary-priced picks have a captured bar; ``not_captured`` when none do.
    """
    items = list(picks)
    captured = [(primary, otc) for primary, otc in items if otc["status"] == "captured"]
    if not captured:
        status = "not_captured"
    elif len(captured) == len(items):
        status = "captured"
    else:
        status = "partial"
    average = round(sum(float(otc["returnPct"]) for _, otc in captured) / len(captured), 6) if captured else None
    primary_average = round(sum(float(primary) for primary, _ in captured) / len(captured), 6) if captured else None
    return {
        "status": status,
        "basis": OPEN_CLOSE_BASIS,
        # Labels joined with "+" when picks were captured from different sources.
        "source": "+".join(sorted({str(otc["source"]) for _, otc in captured})) or None,
        "capturedCount": len(captured),
        "pickCount": len(items),
        "averageReturn": average,
        "primaryAverageReturn": primary_average,
        "gapContribution": (
            gap_contribution(primary_average, average)
            if average is not None and primary_average is not None
            else None
        ),
    }
