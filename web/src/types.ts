export type Since = "last_visit" | "3d" | "7d" | "all";

export interface ChangeSummary {
  counts: Record<string, number>;
  weight: number;
  label: string;
}

export interface AiMeta {
  model: string;
  prompt_version: string;
  run_kind: string;
  recorded_at: string;
}

export interface ThreadRow {
  id: number;
  title: string;
  status: string;
  topic_id: number;
  event_count: number;
  latest_event_date: string | null;
  unverified_count: number;
  changes: ChangeSummary;
}

export interface TopicRow {
  id: number;
  name: string;
  narrative: string | null;
  confirmed: boolean;
  ai: AiMeta | null;
  event_count: number;
  unattached_count: number;
  unattached_changes: ChangeSummary;
  quiet: boolean;
  changes: ChangeSummary;
  threads: ThreadRow[];
}

export interface DomainRow {
  id: number;
  name: string;
  topics: TopicRow[];
  changes: ChangeSummary;
}

export interface Cutoff {
  since: Since;
  after_change_id: number | null;
  after: string | null;
  visit_at: string | null;
}

export interface Overview {
  cutoff: Cutoff;
  latest_change_id: number;
  data_through: string | null;
  domains: DomainRow[];
}

export interface SourceRef {
  raw_item_id: number;
  role: "origin" | "report" | "relay";
  title: string;
  url: string;
  published_at: string | null;
  source: string;
  source_key: string;
  tier: string;
}

export interface EventItem {
  id: number;
  title: string;
  summary: string | null;
  date: string;
  occurred_at: string;
  status: "verified" | "unverified" | "denied" | "stale";
  is_new?: boolean;
  topic_id: number;
  topic: string;
  domain: string;
  thread_id: number | null;
  thread: string | null;
  link_kind: "formal" | "candidate" | null;
  origins: number;
  sources: SourceRef[];
}

export interface ThreadDetail {
  id: number;
  title: string;
  status: string;
  topic: { id: number; name: string };
  domain: string;
  state_points: string[];
  drivers: string[];
  expected_next: string[];
  ai: AiMeta | null;
  version_count: number;
  events: EventItem[];
}

export interface TopicEvents {
  topic: { id: number; name: string; domain: string };
  events: EventItem[];
}

export interface RawItem {
  id: number;
  title: string;
  url: string;
  summary: string | null;
  published_at: string;
  source: string;
  source_key: string;
  tier: string;
  event_id: number | null;
}

export interface TimelinePage<T> {
  mode: "events" | "raw";
  total: number;
  offset: number;
  items: T[];
}

export interface Visit {
  id: number;
  visited_at: string;
  last_change_id: number;
}

export type FlagTarget =
  | { type: "topic" | "thread" | "event"; id: number; label: string }
  | { type: "missing" };
