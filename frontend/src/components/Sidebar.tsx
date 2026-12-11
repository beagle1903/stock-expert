import type { ViewKey } from "../domain/dashboard";
import { navigation } from "../navigation";

export function Sidebar({ activeView, onNavigate }: { activeView: ViewKey; onNavigate: (view: ViewKey) => void }) {
  return (
    <aside className="sidebar" aria-label="Primary navigation">
      <div className="brand">Stock Expert</div>
      <nav className="nav-list">
        {navigation.map(({ key, label, icon: Icon }) => (
          <button
            className={`nav-item ${activeView === key ? "is-active" : ""}`}
            type="button"
            key={key}
            onClick={() => onNavigate(key)}
            aria-current={activeView === key ? "page" : undefined}
          >
            <Icon size={30} weight="regular" aria-hidden="true" />
            <span>{label}</span>
          </button>
        ))}
      </nav>
    </aside>
  );
}
