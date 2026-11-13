import { useEffect, useState, type ReactNode } from "react";
import { fmtDate } from "../api";
import type { AiMeta, ChangeSummary, EventItem, FlagTarget } from "../types";
import { useApp } from "../App";

export function ChangeLabel({ c }: { c: ChangeSummary | undefined }) {
  if (!c || !c.label) return null;
  const strong = (c.counts.narrative_revised ?? 0) + (c.counts.thread_created ?? 0) > 0;
  return <span className={`change ${strong ? "strong" : ""}`}>{c.label}</span>;
}

export function StatusDot({ status }: { status: EventItem["status"] }) {
  return <span className={`dot ${status}`} title={status} aria-label={status} role="img" />;
}

export function StatusTag({ status }: { status: EventItem["status"] }) {
  if (status === "verified") return null;
  return <span className={`status-tag ${status}`}>{status}</span>;
}

export function FlagButton({ target, label = "Flag" }: { target: FlagTarget; label?: string }) {
  const { flag } = useApp();
  return (
    <button className="flag" onClick={(e) => { e.stopPropagation(); flag(target); }}>
      <svg viewBox="0 0 16 16" width="12" height="12" aria-hidden="true">
        <path d="M3 14V2.5M3 2.5h8.5l-1.8 3 1.8 3H3" fill="none" stroke="currentColor" strokeWidth="1.5"
          strokeLinejoin="round" strokeLinecap="round" />
      </svg>
      {label}
    </button>
  );
}

/** The AI's view: one consistent treatment wherever a judgment or projection appears. */
export function AiPanel({ meta, proposal, children, title = "AI view" }: {
  meta: AiMeta | null; proposal?: boolean; children: ReactNode; title?: string;
}) {
  return (
    <div className="ai-panel">
      <div className="ai-head">
        <span className="ai-chip">{title}</span>
        {proposal && <span className="proposal">proposal · not yet confirmed</span>}
        {meta && (
          <span className="ai-meta">
            {meta.model} · {meta.prompt_version} · {fmtDate(meta.recorded_at, true)}
          </span>
        )}
      </div>
      {children}
    </div>
  );
}

const ROLE_LABEL = { origin: "origin", report: "report", relay: "relay" } as const;

export function EventRow({ e, focus, showContext = false, flaggable = true, numberLabel }: {
  e: EventItem; focus?: boolean; showContext?: boolean; flaggable?: boolean; numberLabel?: number;
}) {
  const [open, setOpen] = useState(!!focus);
  useEffect(() => { if (focus) setOpen(true); }, [focus]);
  return (
    <li id={`event-${e.id}`} className={`event ${e.status} ${focus ? "focus" : ""} ${open ? "open" : ""}`}>
      <button className="event-head" onClick={() => setOpen(!open)} aria-expanded={open}>
        {numberLabel !== undefined && <span className="event-num">{numberLabel}</span>}
        <span className="event-date">{fmtDate(e.date)}</span>
        <StatusDot status={e.status} />
        <span className="event-title">
          {e.title}
          {e.is_new && <span className="new">new</span>}
          <StatusTag status={e.status} />
        </span>
        <span className="event-count" title="sources">{e.sources.length}</span>
      </button>
      {showContext && (
        <div className="event-context">
          {e.domain} / {e.topic}{e.thread ? ` / ${e.thread}` : ""}
        </div>
      )}
      {open && (
        <div className="event-body">
          {e.summary && <p className="event-summary">{e.summary}</p>}
          <ul className="sources">
            {e.sources.map((s) => (
              <li key={s.raw_item_id}>
                <span className={`role ${s.role}`}>{ROLE_LABEL[s.role]}</span>
                <span className="src-name">{s.source}</span>
                <a href={s.url} target="_blank" rel="noreferrer noopener">{s.title}</a>
                <span className="src-date">{fmtDate(s.published_at)}</span>
              </li>
            ))}
          </ul>
          {flaggable && (
            <div className="event-actions">
              <FlagButton target={{ type: "event", id: e.id, label: e.title }} label="Flag event" />
            </div>
          )}
        </div>
      )}
    </li>
  );
}

/** Tiny data hook: refetches when `deps` change, ignores stale responses. */
export function useAsync<T>(fn: () => Promise<T>, deps: unknown[]) {
  const key = JSON.stringify(deps);
  const [state, setState] = useState<{ data?: T; error?: string; key?: string }>({});
  useEffect(() => {
    let live = true;
    fn().then(
      (data) => live && setState({ data, key }),
      (err: Error) => live && setState({ error: err.message, key }),
    );
    return () => { live = false; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [key]);
  const current = state.key === key;
  return {
    data: state.data, // keep showing the previous data while the next request is in flight
    error: current ? state.error : undefined,
    loading: !current,
  };
}
