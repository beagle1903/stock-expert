import { Database, SpinnerGap, WarningCircle } from "@phosphor-icons/react";

export function StatusView({
  kind,
  onRetry,
  message,
}: {
  kind: "loading" | "empty" | "error";
  onRetry: () => void;
  message?: string | null;
}) {
  if (kind === "loading") {
    return (
      <section className="panel status-view" aria-live="polite">
        <SpinnerGap size={32} className="spin" aria-hidden="true" />
        <h2>Loading persisted evidence</h2>
        <p>Reading the latest persisted SQLite snapshot.</p>
        <div className="skeleton-lines" aria-hidden="true"><span /><span /><span /></div>
        <button type="button" className="secondary-action" onClick={onRetry}>Retry</button>
      </section>
    );
  }
  if (kind === "error") {
    return (
      <section className="panel status-view" role="alert">
        <WarningCircle size={32} aria-hidden="true" />
        <h2>Persisted evidence could not be loaded</h2>
        <p>{message ?? "The local dashboard APIs did not return persisted evidence."}</p>
        <button type="button" className="secondary-action" onClick={onRetry}>Retry</button>
      </section>
    );
  }
  return (
    <section className="panel status-view" aria-live="polite">
      <Database size={32} aria-hidden="true" />
      <h2>No persisted ideas for this signal date</h2>
      <p>Import the four daily CSV inputs and run the persisted routine before reviewing picks.</p>
      <button type="button" className="secondary-action" onClick={onRetry}>Retry</button>
    </section>
  );
}
