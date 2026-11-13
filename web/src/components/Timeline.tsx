import { useEffect, useState } from "react";
import { api, fmtDate } from "../api";
import { href, useApp } from "../App";
import { EventRow } from "./common";
import type { EventItem, RawItem } from "../types";

const PAGE = 100;

/** The baseline: the same period as a flat chronological list. No grouping, no highlights. */
export function Timeline({ mode }: { mode: "events" | "raw" }) {
  const { since, cursor } = useApp();
  const [items, setItems] = useState<(EventItem | RawItem)[]>([]);
  const [total, setTotal] = useState<number | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    let live = true;
    setItems([]);
    setTotal(null);
    setError(null);
    api.timeline(mode, since, cursor, 0, PAGE).then(
      (p) => { if (live) { setItems(p.items); setTotal(p.total); } },
      (e: Error) => live && setError(e.message),
    );
    return () => { live = false; };
  }, [mode, since, cursor]);

  const more = () => {
    setBusy(true);
    api.timeline(mode, since, cursor, items.length, PAGE).then(
      (p) => { setItems((xs) => [...xs, ...p.items]); setBusy(false); },
      (e: Error) => { setError(e.message); setBusy(false); },
    );
  };

  return (
    <div className="timeline">
      <header className="timeline-head">
        <h1>Timeline</h1>
        <div className="seg small" role="group" aria-label="List">
          <a className={mode === "events" ? "on" : ""} href={href({ view: "timeline", mode: "events" })}>Events</a>
          <a className={mode === "raw" ? "on" : ""} href={href({ view: "timeline", mode: "raw" })}>Raw items</a>
        </div>
        {total !== null && <span className="muted">{total} {mode === "events" ? "events" : "items"}</span>}
      </header>
      {error && <p className="error">Could not load: {error}</p>}
      {total === null && !error && <p className="muted">Loading…</p>}
      {mode === "events" ? (
        <ol className="events flat">
          {(items as EventItem[]).map((e) => <EventRow key={e.id} e={e} showContext flaggable />)}
        </ol>
      ) : (
        <ol className="raw-list">
          {(items as RawItem[]).map((r) => (
            <li key={r.id}>
              <span className="event-date">{fmtDate(r.published_at)}</span>
              <span className="src-name">{r.source}</span>
              <a href={r.url} target="_blank" rel="noreferrer noopener">{r.title}</a>
            </li>
          ))}
        </ol>
      )}
      {total !== null && items.length < total && (
        <button className="ghost more" onClick={more} disabled={busy}>
          {busy ? "Loading…" : `Show ${Math.min(PAGE, total - items.length)} more`}
        </button>
      )}
    </div>
  );
}
