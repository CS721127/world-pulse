import { api, fmtDateTime } from "../api";
import type { RunRow, SourceHealth } from "../types";
import { useAsync } from "./common";

const STATE_LABEL: Record<SourceHealth["state"], string> = {
  ok: "ok", quiet: "quiet", failing: "failing", never_run: "not yet run",
};

const n = (v: unknown) => (typeof v === "number" ? v : 0);
const fmtTokens = (t: number) => (t >= 10000 ? `${Math.round(t / 1000)}k` : t.toLocaleString("en-GB"));

function Funnel({ r }: { r: RunRow }) {
  const s = r.stages;
  const steps: [string, number | string][] = [
    ["new items", n(s.ingest?.counts.new_items)],
    ["pending", n(s.prepare?.counts.pending)],
    ["triaged", n(s.triage?.counts.triaged) + n(s.triage?.counts.triaged_as_duplicate)],
    ["events", n(s.triage?.counts.events)],
    ["judged groups", n(s.merge?.counts.judge_groups)],
    ["new events", n(s.apply?.counts.events_created)],
    ["extended", n(s.apply?.counts.events_extended)],
  ];
  return (
    <ul className="funnel">
      {steps.map(([label, v]) => (
        <li key={label}><span className="num">{v}</span><span className="lbl">{label}</span></li>
      ))}
    </ul>
  );
}

export function Pipeline() {
  const health = useAsync(() => api.health(), []);
  const runs = useAsync(() => api.runs(), []);
  if (health.error || runs.error) return <p className="error pad">Could not load pipeline state: {health.error ?? runs.error}</p>;
  if (!health.data || !runs.data) return <p className="muted pad">Loading…</p>;
  const h = health.data;
  const failing = h.sources.filter((s) => s.state === "failing").length;
  const quiet = h.sources.filter((s) => s.state === "quiet").length;
  return (
    <div className="pipeline">
      <section aria-labelledby="runs-h">
        <h1 id="runs-h" className="page-title">Daily runs</h1>
        <p className="muted lede">
          Each run fetches every source, triages new items, merges reports of one event, and writes events under
          their topics. Runs do not attach events to threads yet.
        </p>
        {runs.data.runs.length === 0 ? (
          <p className="empty-note">No daily run yet. Start one with <code>wp daily</code>.</p>
        ) : (
          <div className="table-wrap">
            <table className="runs">
              <thead>
                <tr>
                  <th scope="col">Run</th><th scope="col">Started</th><th scope="col">Result</th>
                  <th scope="col">Funnel</th><th scope="col" className="r">Model calls</th>
                  <th scope="col" className="r">Tokens in / out</th><th scope="col" className="r">Duration</th>
                </tr>
              </thead>
              <tbody>
                {runs.data.runs.map((r) => {
                  const failedStage = Object.entries(r.stages).find(([, s]) => s.error);
                  return (
                    <tr key={r.id}>
                      <td>#{r.id}</td>
                      <td>{fmtDateTime(r.started_at)}</td>
                      <td>
                        <span className={`pill ${r.ok ? "ok" : r.ended_at ? "failing" : "open"}`}>
                          {r.ok ? "ok" : r.ended_at ? "failed" : "unfinished"}
                        </span>
                        {failedStage && <div className="small muted">{failedStage[0]}: {failedStage[1].error}</div>}
                      </td>
                      <td><Funnel r={r} /></td>
                      <td className="r">{r.usage.calls}{r.usage.failed_calls ? ` (${r.usage.failed_calls} failed)` : ""}</td>
                      <td className="r">{fmtTokens(r.usage.input_tokens)} / {fmtTokens(r.usage.output_tokens)}</td>
                      <td className="r">{r.seconds != null ? `${Math.round(r.seconds / 60 * 10) / 10} min` : "—"}</td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        )}
      </section>

      <section aria-labelledby="src-h">
        <h2 id="src-h" className="section-title">
          Sources <span className="muted">{h.sources.length}{failing ? ` · ${failing} failing` : ""}
            {quiet ? ` · ${quiet} with nothing new for 7+ days` : ""}</span>
        </h2>
        <div className="table-wrap">
          <table className="sources-health">
            <thead>
              <tr>
                <th scope="col">Source</th><th scope="col">State</th><th scope="col">Last success</th>
                <th scope="col">Newest item</th><th scope="col" className="r">New last run</th>
                <th scope="col" className="r">Stored</th>
              </tr>
            </thead>
            <tbody>
              {h.sources.map((s) => (
                <tr key={s.key} className={s.state}>
                  <td><span className="src-name">{s.name}</span> <span className="muted small">{s.tier}</span></td>
                  <td>
                    <span className={`pill ${s.state}`}>{STATE_LABEL[s.state]}</span>
                    {s.fail_streak > 0 && (
                      <div className="small muted" title={s.last_error ?? ""}>
                        {s.fail_streak} run{s.fail_streak > 1 ? "s" : ""} in a row · {(s.last_error ?? "").slice(0, 80)}
                      </div>
                    )}
                  </td>
                  <td>{s.last_ok_at ? fmtDateTime(s.last_ok_at) : "—"}</td>
                  <td>{s.latest_item ? `${s.days_since_item ?? 0} d ago` : "—"}</td>
                  <td className="r">{s.items_last_run ?? "—"}</td>
                  <td className="r">{s.items}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </section>

      {runs.data.topic_suggestions.length > 0 && (
        <section aria-labelledby="sug-h">
          <h2 id="sug-h" className="section-title">Topic suggestions <span className="muted">from triage, not created</span></h2>
          <ul className="suggestions">
            {runs.data.topic_suggestions.map((t) => (
              <li key={`${t.domain}/${t.name}`}>
                <strong>{t.name}</strong> <span className="muted">{t.domain ?? ""} · {t.n} item{t.n > 1 ? "s" : ""}</span>
                <div className="small muted">e.g. {t.example}</div>
              </li>
            ))}
          </ul>
        </section>
      )}
    </div>
  );
}
