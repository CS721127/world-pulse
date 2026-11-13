import { useState } from "react";
import { api, fmtDate } from "../api";
import { href, useApp, type Route } from "../App";
import { AiPanel, ChangeLabel, FlagButton, useAsync } from "./common";
import type { TopicRow } from "../types";

export function OverviewView({ selected }: { selected: Route }) {
  const { since, cursor } = useApp();
  const { data, error, loading } = useAsync(() => api.overview(since, cursor), [since, cursor]);
  if (error) return <p className="error pad">Could not load the overview: {error}</p>;
  if (!data) return <p className="muted pad">Loading…</p>;
  const selThread = selected.view === "structure" ? selected.thread : undefined;
  const selTopic = selected.view === "structure" ? selected.topic : undefined;
  return (
    <div className={`overview ${loading ? "stale" : ""}`}>
      {data.domains.map((d) => (
        <section key={d.id} className="domain">
          <h2 className="domain-name">
            {d.name}
            <ChangeLabel c={d.changes} />
          </h2>
          {d.topics.map((t) => (
            <Topic key={t.id} t={t} selectedThread={selThread} selectedTopic={selTopic} />
          ))}
        </section>
      ))}
    </div>
  );
}

function Topic({ t, selectedThread, selectedTopic }: {
  t: TopicRow; selectedThread?: number; selectedTopic?: number;
}) {
  const [showNarrative, setShowNarrative] = useState(false);
  return (
    <article className={`topic ${t.quiet ? "quiet" : ""}`}>
      <header className="topic-head">
        <h3 className="topic-name">{t.name}</h3>
        {t.quiet ? <span className="quiet-tag">quiet</span> : <ChangeLabel c={t.changes} />}
        <span className="spacer" />
        {t.narrative && (
          <button className="link-btn" onClick={() => setShowNarrative(!showNarrative)} aria-expanded={showNarrative}>
            {showNarrative ? "Hide narrative" : "Narrative"}
          </button>
        )}
      </header>
      {t.narrative && showNarrative && (
        <AiPanel meta={t.ai} proposal={!t.confirmed} title="AI view · where this field stands">
          <p className="narrative">{t.narrative}</p>
          <div className="ai-foot"><FlagButton target={{ type: "topic", id: t.id, label: t.name }}
            label="Flag narrative" /></div>
        </AiPanel>
      )}
      {(t.threads.length > 0 || t.unattached_count > 0) && (
        <ul className="threads">
          {t.threads.map((th) => (
            <li key={th.id}>
              <a className={`thread-row ${selectedThread === th.id ? "selected" : ""}`}
                href={href({ view: "structure", thread: th.id })}>
                <span className="thread-title">{th.title}</span>
                <ChangeLabel c={th.changes} />
                <span className="thread-meta">
                  {th.event_count} ev · {fmtDate(th.latest_event_date)}
                </span>
              </a>
            </li>
          ))}
          {t.unattached_count > 0 && (
            <li>
              <a className={`thread-row loose ${selectedTopic === t.id ? "selected" : ""}`}
                href={href({ view: "structure", topic: t.id })}>
                <span className="thread-title">
                  {t.unattached_count} event{t.unattached_count === 1 ? "" : "s"} outside any thread
                </span>
                <ChangeLabel c={t.unattached_changes} />
              </a>
            </li>
          )}
        </ul>
      )}
    </article>
  );
}
