import { useEffect, useRef, useState } from "react";
import { api } from "../api";
import type { FlagTarget } from "../types";

const PROMPTS: Record<string, string> = {
  topic: "What looks wrong? A narrative that is vague or off, a topic that should be split or merged…",
  thread: "What looks wrong? An event that does not belong, a hollow or wrong state point, a bad expectation…",
  event: "What looks wrong? Two events that are one, the wrong thread or topic, the wrong status, a bad title…",
  missing: "What story did WorldPulse miss? A sentence is enough.",
};

export function FlagDialog({ target, onClose, onDone }: {
  target: FlagTarget; onClose: () => void; onDone: (msg: string) => void;
}) {
  const ref = useRef<HTMLDialogElement>(null);
  const [note, setNote] = useState("");
  const [url, setUrl] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  useEffect(() => {
    const d = ref.current;
    d?.showModal();
    return () => d?.close();
  }, []);

  const submit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!note.trim()) return;
    setBusy(true);
    setError(null);
    try {
      await api.correct({
        target_type: target.type,
        target_id: target.type === "missing" ? null : target.id,
        note: note.trim(),
        url: target.type === "missing" && url.trim() ? url.trim() : null,
      });
      onDone(target.type === "missing" ? "Missed story recorded." : "Flag recorded. Thank you.");
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  };

  const heading = target.type === "missing" ? "Report a missed story" : `Flag this ${target.type}`;
  return (
    <dialog ref={ref} className="flag-dialog" onClose={onClose} onCancel={onClose}>
      <form onSubmit={submit}>
        <h2>{heading}</h2>
        {target.type !== "missing" && <p className="flag-target">{target.label}</p>}
        <label>
          <span>Note</span>
          <textarea autoFocus rows={4} value={note} onChange={(e) => setNote(e.target.value)}
            placeholder={PROMPTS[target.type]} required />
        </label>
        {target.type === "missing" && (
          <label>
            <span>Link (optional)</span>
            <input type="url" value={url} onChange={(e) => setUrl(e.target.value)} placeholder="https://…" />
          </label>
        )}
        <p className="muted small">
          Recorded as a correction. It never overwrites the AI's judgment; it is applied as a new version.
        </p>
        {error && <p className="error">{error}</p>}
        <div className="dialog-actions">
          <button type="button" className="ghost" onClick={onClose}>Cancel</button>
          <button type="submit" className="primary" disabled={busy || !note.trim()}>
            {busy ? "Saving…" : "Save"}
          </button>
        </div>
      </form>
    </dialog>
  );
}
