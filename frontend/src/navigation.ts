import {
  ClipboardText,
  Database,
  Gauge,
  Pulse,
  Robot,
  Stack,
  Star,
} from "@phosphor-icons/react";

export const navigation = [
  { key: "overview", label: "Overview", icon: Gauge },
  { key: "picks", label: "Today's Picks", icon: Star },
  { key: "reviews", label: "Reviews", icon: ClipboardText },
  { key: "snapshots", label: "Snapshots", icon: Stack },
  { key: "diagnostics", label: "Strategy Lab", icon: Pulse },
  { key: "llm", label: "LLM Pilot", icon: Robot },
  { key: "runs", label: "Data & Runs", icon: Database },
] as const;
