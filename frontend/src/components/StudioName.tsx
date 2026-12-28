"use client";

import { useState } from "react";
import { api, errorText, type StudioJob } from "@/lib/api";
import { Dialog } from "./Dialog";

/** Give a Studio result a name of your own; empty takes it off. */
export function NameDialog({
  job,
  onClose,
  onDone,
}: {
  job: StudioJob;
  onClose: () => void;
  onDone: (job: StudioJob) => void;
}) {
  const [name, setName] = useState(job.name || "");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    if (busy) return;
    setBusy(true);
    setError(null);
    try {
      onDone(await api.updateStudioJob(job.id, { name }));
    } catch (err) {
      setError(errorText(err, "Couldn't save the name"));
      setBusy(false);
    }
  };
  return (
    <Dialog title={job.name ? "Rename" : "Name this"} onClose={onClose}>
      <form onSubmit={save} className="space-y-3">
        <input
          value={name}
          onChange={(e) => setName(e.target.value)}
          maxLength={80}
          placeholder="e.g. Maya thumbnail final"
          aria-label="Name"
          className="input w-full"
        />
        <p className="text-xs text-ink-400">
          You can search for it, and a download gets this name.{job.name ? " Leave it empty to take the name off." : ""}
        </p>
        {error && (
          <p className="text-xs text-accent" role="alert">
            {error}
          </p>
        )}
        <div className="flex justify-end gap-2">
          <button type="button" className="btn-ghost text-sm" onClick={onClose}>
            Cancel
          </button>
          <button type="submit" className="btn-primary text-sm" disabled={busy || (!job.name && !name.trim())}>
            Save
          </button>
        </div>
      </form>
    </Dialog>
  );
}
