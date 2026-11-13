import { Fragment, useEffect } from "react";
import { api } from "../api";
import { href, useApp } from "../App";
import { AiPanel, EventRow, FlagButton, useAsync } from "./common";

/** Render "[#12]" citations as links to the cited event in this thread. */
function Cited({ text, threadId, numbers }: { text: string; threadId: number; numbers: Map<number, number> }) {
  const parts = text.split(/(\[#\d+\])/g);
  return (
    <>
      {parts.map((p, i) => {
        const m = p.match(/^\[#(\d+)\]$/);
        if (!m) return <Fragment key={i}>{p}</Fragment>;
        const id = Number(m[1]);
        return (
          <a key={i} className="cite" href={href({ view: "structure", thread: threadId, event: id })}
            title={`Event ${id}`}>
            {numbers.get(id) ?? id}
          </a>
        );
      })}
    </>
  );
}

export function ThreadView({ id, focusEvent }: { id: number; focusEvent?: number }) {
  const { since, cursor } = useApp();
  const { data, error, loading } = useAsync(() => api.thread(id, since, cursor), [id, since, cursor]);

  useEffect(() => {
    if (focusEvent && data?.id === id) {
      document.getElementById(`event-${focusEvent}`)?.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }, [focusEvent, data, id]);

  if (error) return <p className="error pad">Could not load this thread: {error}</p>;
  if (!data || data.id !== id) return <p className="muted pad">Loading…</p>;

  // Citation numbers follow the event list's chronological order (oldest = 1).
  const chrono = [...data.events].reverse();
  const numbers = new Map(chrono.map((e, i) => [e.id, i + 1]));
  const newCount = data.events.filter((e) => e.is_new).length;

  return (
    <article className={`detail ${loading ? "stale" : ""}`}>
      <a className="back" href="#/">← All topics</a>
      <div className="crumbs">
        {data.domain} / <a href={href({ view: "structure", topic: data.topic.id })}>{data.topic.name}</a>
      </div>
      <header className="detail-head">
        <h1>{data.title}</h1>
        <FlagButton target={{ type: "thread", id: data.id, label: data.title }} label="Flag thread" />
      </header>

      <AiPanel meta={data.ai} title="AI view">
        <h4>Where it stands</h4>
        <ul className="points">
          {data.state_points.map((p, i) => (
            <li key={i}><Cited text={p} threadId={data.id} numbers={numbers} /></li>
          ))}
        </ul>
        {data.drivers.length > 0 && (
          <>
            <h4>Drivers</h4>
            <ul className="points">
              {data.drivers.map((p, i) => (
                <li key={i}><Cited text={p} threadId={data.id} numbers={numbers} /></li>
              ))}
            </ul>
          </>
        )}
        {data.expected_next.length > 0 && (
          <>
            <h4>Expected next</h4>
            <ul className="points expected">
              {data.expected_next.map((p, i) => (
                <li key={i}><Cited text={p} threadId={data.id} numbers={numbers} /></li>
              ))}
            </ul>
          </>
        )}
      </AiPanel>

      <h2 className="section-title">
        Events <span className="muted">{data.events.length}{newCount ? ` · ${newCount} new` : ""}</span>
      </h2>
      <ol className="events">
        {data.events.map((e) => (
          <EventRow key={e.id} e={e} focus={e.id === focusEvent}
            numberLabel={numbers.get(e.id)} />
        ))}
      </ol>
    </article>
  );
}
