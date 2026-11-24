import type {
  EventItem, Health, Overview, RawItem, Runs, Since, ThreadDetail, TimelinePage, TopicEvents, Visit,
} from "./types";

async function get<T>(path: string): Promise<T> {
  const r = await fetch(path);
  if (!r.ok) throw new Error(`${r.status} ${r.statusText}`);
  return r.json() as Promise<T>;
}

function sinceQuery(since: Since, cursor: number | null): string {
  const q = new URLSearchParams({ since });
  if (since === "last_visit" && cursor !== null) q.set("cursor", String(cursor));
  return q.toString();
}

export const api = {
  overview: (since: Since, cursor: number | null) => get<Overview>(`/api/overview?${sinceQuery(since, cursor)}`),
  thread: (id: number, since: Since, cursor: number | null) =>
    get<ThreadDetail>(`/api/threads/${id}?${sinceQuery(since, cursor)}`),
  topicEvents: (id: number, since: Since, cursor: number | null) =>
    get<TopicEvents>(`/api/topics/${id}/events?${sinceQuery(since, cursor)}`),
  timeline: <T extends EventItem | RawItem>(mode: "events" | "raw", since: Since, cursor: number | null,
    offset: number, limit = 100) =>
    get<TimelinePage<T>>(`/api/timeline?mode=${mode}&${sinceQuery(since, cursor)}&offset=${offset}&limit=${limit}`),
  health: () => get<Health>("/api/health"),
  runs: () => get<Runs>("/api/runs"),
  visit: async (): Promise<{ previous: Visit | null; current_change_id: number }> => {
    const r = await fetch("/api/visits", { method: "POST" });
    if (!r.ok) throw new Error(`${r.status}`);
    return r.json();
  },
  correct: async (body: { target_type: string; target_id?: number | null; note: string; url?: string | null }) => {
    const r = await fetch("/api/corrections", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    if (!r.ok) {
      const detail = await r.json().catch(() => ({}));
      throw new Error(typeof detail.detail === "string" ? detail.detail : `${r.status}`);
    }
    return r.json();
  },
};

export function fmtDate(iso: string | null | undefined, withYear = false): string {
  if (!iso) return "";
  const d = new Date(iso.length === 10 ? `${iso}T00:00:00Z` : iso);
  if (Number.isNaN(d.getTime())) return iso.slice(0, 10);
  return d.toLocaleDateString("en-GB", {
    day: "numeric", month: "short", ...(withYear ? { year: "numeric" } : {}), timeZone: "UTC",
  });
}

export function fmtDateTime(iso: string | null | undefined): string {
  if (!iso) return "";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
}
