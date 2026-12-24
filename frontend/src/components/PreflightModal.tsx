"use client";
import { useEffect, useState } from "react";
import { Dialog } from "@/components/Dialog";
import { api, CostEstimate, PreflightCheck, PreflightResult, RenderPlan, errorText } from "@/lib/api";

const usd = (n: number) => `$${n.toFixed(2)}`;
const count = (n: number, word: string) => `${n} ${word}${n === 1 ? "" : "s"}`;

/** Plain sentences for what "Generate video" does and costs right now. */
export function renderPlanLines(plan: RenderPlan): string[] {
  const lines: string[] = [];
  if (plan.voiceover === "new")
    lines.push(
      plan.voiceover_changed
        ? `Voiceover: the spoken script or voice changed, so a new voiceover is made (about ${usd(plan.voiceover_cost)}).`
        : `Voiceover: a new one is made (about ${usd(plan.voiceover_cost)}).`
    );
  else if (plan.voiceover === "reuse") lines.push("Voiceover: unchanged, so it is reused at no charge.");
  else if (plan.voiceover === "upload") lines.push("Voiceover: your uploaded file, no charge.");
  else lines.push("Voiceover: none (silent).");
  if (plan.reuse > 0)
    lines.push(
      plan.reuse === 1
        ? "1 clip still matches its shot and is reused at no charge."
        : `${plan.reuse} clips still match their shots and are reused at no charge.`
    );
  if (plan.in_flight > 0)
    lines.push(`${count(plan.in_flight, "clip")} already being made: waited for, not paid for again.`);
  const made = plan.shots.filter((s) => s.action === "generate");
  for (const reason of Array.from(new Set(made.map((s) => s.reason)))) {
    const group = made.filter((s) => s.reason === reason);
    const cost = group.reduce((sum, s) => sum + s.cost, 0);
    lines.push(
      `Shot${group.length === 1 ? "" : "s"} ${group.map((s) => s.shot_order).join(", ")}: new ${
        group.every((s) => s.lipsync) ? "lip-sync " : ""
      }clip${group.length === 1 ? "" : "s"} (${reason}), about ${usd(cost)}.`
    );
  }
  return lines;
}

export function PreflightModal({
  projectId,
  onClose,
  onConfirm,
}: {
  projectId: number;
  onClose: () => void;
  onConfirm: (force: boolean) => void;
}) {
  const [result, setResult] = useState<PreflightResult | null>(null);
  const [cost, setCost] = useState<CostEstimate | null>(null);
  const [plan, setPlan] = useState<RenderPlan | null | undefined>(undefined);
  const [error, setError] = useState<string | null>(null);

  useEffect(() => {
    api.preflight(projectId).then(setResult).catch((e) => setError(errorText(e)));
    api.costEstimate(projectId).then(setCost).catch(() => setCost(null));
    api.renderPlan(projectId).then(setPlan).catch(() => setPlan(null));
  }, [projectId]);

  const problems = result
    ? [...result.checks.filter((c) => c.status === "fail"), ...result.checks.filter((c) => c.status === "warn")]
    : [];
  const passed = result ? result.checks.filter((c) => c.status === "ok") : [];
  // The full price only if what is reused can't be worked out.
  const price = plan ? plan.total : plan === null && cost ? cost.total : null;

  return (
    <Dialog
      title="Before you make the video"
      onClose={onClose}
      className="max-w-lg max-h-[calc(100dvh-2rem)]!"
    >
      <p className="text-xs text-ink-400 -mt-2">Checks for problems before anything is paid for.</p>

      {error && (
        <p className="text-sm text-accent" role="alert">
          {error}
        </p>
      )}
      {!result && !error && <p className="text-ink-300 text-sm">Checking…</p>}

      {result && (
        <>
          {problems.length > 0 && (
            <div className="space-y-2">
              <p className="text-sm text-ink-200">
                {result.summary === "fail"
                  ? "Something needs fixing first:"
                  : "Worth a look. You can still generate the video:"}
              </p>
              {problems.map((c) => (
                <CheckRow key={c.id} c={c} />
              ))}
            </div>
          )}

          {passed.length > 0 && (
            <details className="rounded-md border border-emerald-500/40 bg-emerald-500/10 px-3">
              <summary className="cursor-pointer min-h-11 flex items-center justify-between gap-3 text-sm">
                <span className="text-emerald-300">
                  ✓ {problems.length === 0 ? "Everything is ready" : "Everything else is ready"}
                </span>
                <span className="text-xs text-ink-300">Show checks</span>
              </summary>
              <ul className="pb-3 space-y-1.5 text-xs">
                {passed.map((c) => (
                  <li key={c.id}>
                    <span className="text-ink-100">{c.label}:</span>{" "}
                    <span className="text-ink-300">
                      {c.message}
                      {c.detail && ` ${c.detail}`}
                    </span>
                  </li>
                ))}
              </ul>
            </details>
          )}

          {plan && (
            <div className="rounded-md border border-ink-700 bg-ink-800/50 p-3">
              <div className="text-sm text-ink-200">What will be made</div>
              <ul className="mt-2 space-y-1 text-xs text-ink-300 list-disc pl-4">
                {renderPlanLines(plan).map((l, i) => (
                  <li key={i}>{l}</li>
                ))}
              </ul>
              <div className="text-xs text-ink-400 pt-2">
                The prices are estimates. Putting the video together is free.
              </div>
            </div>
          )}

          {cost && (
            <details className="rounded-md border border-ink-700 bg-ink-800/50 px-3">
              <summary className="cursor-pointer min-h-11 text-sm flex items-center justify-between gap-3">
                <span className="text-ink-200">
                  {plan ? "Full price if everything were made new" : "What the price is made of"}
                </span>
                <span className="font-semibold text-ink-100 whitespace-nowrap">about {usd(cost.total)}</span>
              </summary>
              <div className="pb-3 space-y-1">
                {cost.lines.map((l, i) => (
                  <div key={i} className="flex justify-between gap-3 text-xs text-ink-300">
                    <span>{costItem(l.item)}</span>
                    <span>{usd(l.cost)}</span>
                  </div>
                ))}
                <div className="text-xs text-ink-400 pt-1">These are estimates. The real price can differ a little.</div>
              </div>
            </details>
          )}

          {/* Always in view, however long the list above is: the price and the buttons. */}
          <div className="sticky -bottom-5 -mx-5 -mb-5 px-5 py-3 border-t border-ink-800 bg-ink-900 flex flex-wrap items-center justify-between gap-x-3 gap-y-2">
            <div className="text-sm font-semibold text-ink-100">
              {price !== null && (price > 0 ? `About ${usd(price)}` : "Free")}
            </div>
            <div className="flex flex-wrap gap-2 ml-auto">
              <button className="btn-ghost" onClick={onClose}>
                Not now
              </button>
              {result.summary === "fail" ? (
                <button
                  className="btn-ghost"
                  onClick={() => onConfirm(true)}
                  title="Starts the video although something above needs fixing"
                >
                  Generate anyway
                </button>
              ) : (
                <button className="btn-primary" onClick={() => onConfirm(false)}>
                  Generate video →
                </button>
              )}
            </div>
          </div>
        </>
      )}
    </Dialog>
  );
}

/** The estimate's lines in plain words ("Voiceover TTS (120 chars)"). */
const costItem = (item: string) =>
  item.replace(" (chat)", "").replace("Voiceover TTS", "Voiceover").replace(" chars)", " characters)");

function CheckRow({ c }: { c: PreflightCheck }) {
  const tone =
    c.status === "warn"
      ? "border-amber-500/40 bg-amber-500/10 text-amber-300"
      : "border-red-500/40 bg-red-500/10 text-red-300";
  const icon = c.status === "warn" ? "!" : "✕";
  return (
    <div className={`flex gap-3 p-3 rounded-md border ${tone}`}>
      <div className="w-5 text-center font-semibold">{icon}</div>
      <div className="flex-1 min-w-0">
        <div className="text-sm font-medium text-ink-100">{c.label}</div>
        <div className="text-xs text-ink-200 mt-0.5">{c.message}</div>
        {c.detail && <div className="text-xs text-ink-300 mt-1">{c.detail}</div>}
      </div>
    </div>
  );
}
