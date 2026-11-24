import { createContext, useCallback, useContext, useEffect, useRef, useState } from "react";
import { api, fmtDateTime } from "./api";
import type { FlagTarget, Health, Since, Visit } from "./types";
import { FlagDialog } from "./components/FlagDialog";
import { OverviewView } from "./components/Overview";
import { ThreadView } from "./components/ThreadView";
import { TopicView } from "./components/TopicView";
import { Timeline } from "./components/Timeline";
import { Pipeline } from "./components/Pipeline";

// ------------------------------------------------------------- routing ----
export type Route =
  | { view: "structure"; thread?: number; topic?: number; event?: number }
  | { view: "timeline"; mode: "events" | "raw" }
  | { view: "pipeline" };

function parse(hash: string): Route {
  const [path, query] = hash.replace(/^#\/?/, "").split("?");
  const parts = path.split("/").filter(Boolean);
  const params = new URLSearchParams(query ?? "");
  if (parts[0] === "pipeline") return { view: "pipeline" };
  if (parts[0] === "timeline") return { view: "timeline", mode: params.get("mode") === "raw" ? "raw" : "events" };
  const event = params.get("event") ? Number(params.get("event")) : undefined;
  if (parts[0] === "thread" && parts[1]) return { view: "structure", thread: Number(parts[1]), event };
  if (parts[0] === "topic" && parts[1]) return { view: "structure", topic: Number(parts[1]), event };
  return { view: "structure" };
}

export function href(r: Route): string {
  if (r.view === "pipeline") return "#/pipeline";
  if (r.view === "timeline") return `#/timeline${r.mode === "raw" ? "?mode=raw" : ""}`;
  const ev = r.event ? `?event=${r.event}` : "";
  if (r.thread) return `#/thread/${r.thread}${ev}`;
  if (r.topic) return `#/topic/${r.topic}${ev}`;
  return "#/";
}

function useRoute(): Route {
  const [route, setRoute] = useState(() => parse(location.hash));
  useEffect(() => {
    const on = () => setRoute(parse(location.hash));
    window.addEventListener("hashchange", on);
    return () => window.removeEventListener("hashchange", on);
  }, []);
  return route;
}

// ------------------------------------------------------------- context ----
interface Ctx {
  since: Since;
  cursor: number | null;
  flag: (t: FlagTarget) => void;
}
const AppCtx = createContext<Ctx>({ since: "7d", cursor: null, flag: () => {} });
export const useApp = () => useContext(AppCtx);

const SINCE_OPTIONS: { value: Since; label: string }[] = [
  { value: "last_visit", label: "Last visit" },
  { value: "3d", label: "3 days" },
  { value: "7d", label: "7 days" },
  { value: "all", label: "All" },
];

function loadSince(): Since {
  try {
    const v = localStorage.getItem("wp.since");
    if (v === "last_visit" || v === "3d" || v === "7d" || v === "all") return v;
  } catch { /* storage unavailable */ }
  return "7d";
}

export default function App() {
  const route = useRoute();
  const [since, setSinceState] = useState<Since>(loadSince);
  const [previous, setPrevious] = useState<Visit | null | undefined>(undefined);
  const [flagTarget, setFlagTarget] = useState<FlagTarget | null>(null);
  const [toast, setToast] = useState<string | null>(null);
  const visited = useRef(false);
  const [health, setHealth] = useState<Health | null>(null);

  useEffect(() => {
    const load = () => api.health().then(setHealth).catch(() => setHealth(null));
    load();
    const t = window.setInterval(load, 5 * 60 * 1000);
    return () => window.clearInterval(t);
  }, []);

  useEffect(() => {
    if (visited.current) return; // StrictMode runs effects twice in development
    visited.current = true;
    api.visit().then((v) => setPrevious(v.previous)).catch(() => setPrevious(null));
  }, []);

  const setSince = (s: Since) => {
    setSinceState(s);
    try { localStorage.setItem("wp.since", s); } catch { /* ignore */ }
  };
  const flag = useCallback((t: FlagTarget) => setFlagTarget(t), []);
  const cursor = previous ? previous.last_change_id : previous === null ? 0 : null;

  const onFlagged = (msg: string) => {
    setFlagTarget(null);
    setToast(msg);
    window.setTimeout(() => setToast(null), 3500);
  };

  const ready = since !== "last_visit" || previous !== undefined;
  const detailOpen = route.view === "structure" && (route.thread || route.topic);

  return (
    <AppCtx.Provider value={{ since, cursor, flag }}>
      <header className="topbar">
        <div className="topbar-inner">
          <a className="wordmark" href="#/" aria-label="WorldPulse home">
            <span className="mark" aria-hidden="true" />
            WorldPulse
          </a>
          <nav className="views" aria-label="View">
            <a href="#/" className={route.view === "structure" ? "on" : ""}>Structure</a>
            <a href={href({ view: "timeline", mode: "events" })} className={route.view === "timeline" ? "on" : ""}>
              Timeline
            </a>
            <a href={href({ view: "pipeline" })} className={route.view === "pipeline" ? "on" : ""}>Pipeline</a>
          </nav>
          <div className="since" role="group" aria-label="Show changes since">
            <span className="since-label">Since</span>
            <div className="seg">
              {SINCE_OPTIONS.map((o) => (
                <button key={o.value} className={since === o.value ? "on" : ""} onClick={() => setSince(o.value)}
                  aria-pressed={since === o.value}>
                  {o.label}
                </button>
              ))}
            </div>
          </div>
          <button className="ghost missed" onClick={() => flag({ type: "missing" })}>Report a missed story</button>
        </div>
      </header>

      {health && health.stale && (
        <div className="run-warning" role="alert">
          {health.never_run
            ? <>Daily collection has not run yet. Run <code>wp daily</code> or install the scheduled job.</>
            : <>Daily collection last succeeded {fmtDateTime(health.last_success_at)}, more than {health.gap_hours} hours
              ago. New events may be missing. <a href="#/pipeline">See the pipeline</a>.</>}
        </div>
      )}

      <div className="notice">
        <span className="last-run">
          {health?.last_success_at ? <>Last collected {fmtDateTime(health.last_success_at)}</> : <>No daily run yet</>}
        </span>
        {" · "}
        {since === "last_visit" ? (
          previous ? (
            <>Showing changes since your last visit, {fmtDateTime(previous.visited_at)}.</>
          ) : previous === null ? (
            <>This is your first recorded visit, so everything counts as new.</>
          ) : null
        ) : health?.never_run ? (
          <>The data is a two-week backfill (28 Oct to 13 Nov) until daily collection runs.
            {since === "7d" ? " Showing the last 7 days by default." : ""}</>
        ) : (
          <>{since === "7d" ? "Showing changes from the last 7 days." : since === "3d" ? "Showing changes from the last 3 days." : "Showing everything."}</>
        )}
      </div>

      <main className={`page ${route.view} ${detailOpen ? "detail-open" : ""}`}>
        {!ready ? (
          <p className="muted pad">Loading…</p>
        ) : route.view === "timeline" ? (
          <Timeline mode={route.mode} />
        ) : route.view === "pipeline" ? (
          <Pipeline />
        ) : (
          <div className="split">
            <section className="list-pane" aria-label="Structure">
              <OverviewView selected={route} />
            </section>
            <section className="detail-pane" aria-label="Detail">
              {route.thread ? (
                <ThreadView id={route.thread} focusEvent={route.event} />
              ) : route.topic ? (
                <TopicView id={route.topic} focusEvent={route.event} />
              ) : (
                <div className="empty-detail">
                  <p>Select a thread to see where the story stands, what drives it, what is expected next, and
                    its events with their sources.</p>
                  <p className="legend">
                    <span className="legend-item"><span className="dot verified" /> verified</span>
                    <span className="legend-item"><span className="dot unverified" /> unverified</span>
                    <span className="legend-item"><span className="ai-chip">AI view</span> the AI's reading,
                      kept apart from the facts</span>
                  </p>
                </div>
              )}
            </section>
          </div>
        )}
      </main>

      {flagTarget && <FlagDialog target={flagTarget} onClose={() => setFlagTarget(null)} onDone={onFlagged} />}
      {toast && <div className="toast" role="status">{toast}</div>}
    </AppCtx.Provider>
  );
}
