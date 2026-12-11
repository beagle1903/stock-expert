import { CalendarBlank, Clock } from "@phosphor-icons/react";
import type { DashboardData } from "../domain/dashboard";
import { displayDate } from "../format";

export function RunTimeline({ data }: { data: DashboardData }) {
  return (
    <section className="panel run-timeline" aria-labelledby="timeline-title">
      <h2 id="timeline-title"><Clock size={18} aria-hidden="true" /> Run timeline</h2>
      <ol>
        {data.runSteps.map((step) => (
          <li key={step.id}>
            <span className="timeline-number">{step.id}</span>
            <strong>{step.label}</strong>
            <span>{step.detail}</span>
          </li>
        ))}
      </ol>
      <div className="price-basis">
        <CalendarBlank size={25} aria-hidden="true" />
        <span><strong>Previous close → latest</strong><br />{displayDate(data.signalDate)}</span>
      </div>
    </section>
  );
}
