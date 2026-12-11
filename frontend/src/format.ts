export function fixed(value: number) {
  return value.toFixed(4);
}

export function signedFixed(value: number) {
  return `${value > 0 ? "+" : ""}${value.toFixed(4)}`;
}

export function percent(value: number, digits = 2) {
  return `${value > 0 ? "+" : ""}${(value * 100).toFixed(digits)}%`;
}

export function ratioPercent(value: number, digits = 1) {
  return `${(value * 100).toFixed(digits)}%`;
}

export function label(value: string) {
  return value.replaceAll("_", " ");
}

export function valueTone(value: number) {
  if (value > 0) return "positive";
  if (value < 0) return "negative";
  return "neutral";
}

export function displayDate(value: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return value;
  return new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short", year: "numeric" })
    .format(new Date(`${value}T12:00:00`));
}

export function reviewDate(value: string) {
  if (!/^\d{4}-\d{2}-\d{2}$/.test(value)) return value.replace(" 2026", "");
  return new Intl.DateTimeFormat("en-GB", { day: "2-digit", month: "short" })
    .format(new Date(`${value}T12:00:00`));
}
