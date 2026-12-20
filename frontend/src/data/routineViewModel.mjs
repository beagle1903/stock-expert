function plural(count, noun) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

/**
 * The preview's "CSV market date" cell: what fiyat.csv's Zaman column says,
 * read-only. A missing payload (older API) reads as unverified.
 */
export function marketDateSummary(marketDate) {
  const status = marketDate?.status ?? "unavailable";
  const date = marketDate?.date ?? null;
  const stale = marketDate?.staleRowCount ?? 0;
  if (status === "match" && date) {
    return {
      status,
      date,
      label: null,
      detail: stale > 0 ? `Matches signal · ${plural(stale, "stale row")} excluded` : "Matches signal",
      attention: false,
    };
  }
  if (status === "mismatch" && date) {
    return { status, date, label: null, detail: "Differs from signal date", attention: true };
  }
  if (status === "unreadable") {
    return { status, date: null, label: "Not verified", detail: "fiyat.csv could not be read", attention: true };
  }
  return { status: "unavailable", date: null, label: "Not verified", detail: "No readable Zaman market date", attention: true };
}
