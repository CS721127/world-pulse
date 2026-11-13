import { useEffect } from "react";
import { api } from "../api";
import { useApp } from "../App";
import { EventRow, FlagButton, useAsync } from "./common";

export function TopicView({ id, focusEvent }: { id: number; focusEvent?: number }) {
  const { since, cursor } = useApp();
  const { data, error, loading } = useAsync(() => api.topicEvents(id, since, cursor), [id, since, cursor]);

  useEffect(() => {
    if (focusEvent && data?.topic.id === id) {
      document.getElementById(`event-${focusEvent}`)?.scrollIntoView({ block: "center", behavior: "smooth" });
    }
  }, [focusEvent, data, id]);

  if (error) return <p className="error pad">Could not load this topic: {error}</p>;
  if (!data || data.topic.id !== id) return <p className="muted pad">Loading…</p>;
  const newCount = data.events.filter((e) => e.is_new).length;
  return (
    <article className={`detail ${loading ? "stale" : ""}`}>
      <a className="back" href="#/">← All topics</a>
      <div className="crumbs">{data.topic.domain}</div>
      <header className="detail-head">
        <h1>{data.topic.name}</h1>
        <FlagButton target={{ type: "topic", id: data.topic.id, label: data.topic.name }} label="Flag topic" />
      </header>
      <p className="muted lede">
        Events under this topic that belong to no thread. They stay here on purpose: a wrong connection is
        worse than none.
      </p>
      <h2 className="section-title">
        Events <span className="muted">{data.events.length}{newCount ? ` · ${newCount} new` : ""}</span>
      </h2>
      <ol className="events">
        {data.events.map((e) => <EventRow key={e.id} e={e} focus={e.id === focusEvent} />)}
      </ol>
    </article>
  );
}
