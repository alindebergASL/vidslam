"use client";
import { useCallback, useEffect, useState } from "react";
import { api } from "@/lib/api";

// Settings → Security: two-step sign-in with an authenticator app (TOTP),
// backup codes, and "sign out everywhere".

type Status = Awaited<ReturnType<typeof api.mfaStatus>>;
type Setup = Awaited<ReturnType<typeof api.mfaSetup>>;

function errText(e: any): string {
  return e?.detail || e?.message || "Something went wrong";
}

function BackupCodes({ codes, onDone }: { codes: string[]; onDone: () => void }) {
  const [copied, setCopied] = useState(false);
  return (
    <div className="space-y-3">
      <div className="text-sm text-ink-200">
        Save these backup codes somewhere safe (a password manager is ideal). Each one signs
        you in once if you lose your phone. <strong>They won't be shown again.</strong>
      </div>
      <div className="grid grid-cols-2 gap-2 font-mono text-sm bg-ink-900 border border-ink-700 rounded p-3">
        {codes.map((c) => (
          <div key={c}>{c}</div>
        ))}
      </div>
      <div className="flex gap-2">
        <button
          type="button"
          className="btn-ghost text-sm"
          onClick={async () => {
            try {
              await navigator.clipboard.writeText(codes.join("\n"));
              setCopied(true);
            } catch {
              /* clipboard blocked: the codes are on screen */
            }
          }}
        >
          {copied ? "Copied" : "Copy codes"}
        </button>
        <button type="button" className="btn-primary text-sm" onClick={onDone}>
          I've saved them
        </button>
      </div>
    </div>
  );
}

export function SecurityPanel() {
  const [status, setStatus] = useState<Status | null>(null);
  const [setup, setSetup] = useState<Setup | null>(null);
  const [code, setCode] = useState("");
  const [password, setPassword] = useState("");
  const [codes, setCodes] = useState<string[] | null>(null);
  const [mode, setMode] = useState<"idle" | "disable" | "regen">("idle");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);

  const load = useCallback(() => {
    api.mfaStatus().then(setStatus).catch((e) => setError(errText(e)));
  }, []);
  useEffect(load, [load]);

  const run = async (fn: () => Promise<void>) => {
    setError(null);
    setBusy(true);
    try {
      await fn();
    } catch (e) {
      setError(errText(e));
    } finally {
      setBusy(false);
    }
  };

  const reset = () => {
    setSetup(null);
    setCode("");
    setPassword("");
    setMode("idle");
    setError(null);
  };

  return (
    <section className="card p-4 mb-6">
      <h2 className="text-lg font-medium mb-1">Security</h2>
      <p className="text-sm text-ink-300 mb-4">
        Two-step sign-in asks for a 6-digit code from an authenticator app (Google Authenticator,
        1Password, Authy…) after the password. Sign-ins last{" "}
        {status?.session_hours ?? 12} hours.
      </p>

      {!status ? (
        <div className="text-sm text-ink-400">Loading…</div>
      ) : codes ? (
        <BackupCodes
          codes={codes}
          onDone={() => {
            setCodes(null);
            reset();
            load();
          }}
        />
      ) : status.enabled ? (
        <div className="space-y-3">
          <div className="text-sm">
            <span className="inline-block rounded-full border border-emerald-500/40 bg-emerald-500/10 text-emerald-300 px-2 py-0.5 text-xs mr-2">
              On
            </span>
            Two-step sign-in is on. Backup codes left: {status.backup_codes_left}
          </div>
          {mode === "idle" && (
            <div className="flex flex-wrap gap-2">
              <button className="btn-ghost text-sm" onClick={() => setMode("regen")}>
                New backup codes
              </button>
              <button className="btn-ghost text-sm" onClick={() => setMode("disable")}>
                Turn off
              </button>
            </div>
          )}
          {mode !== "idle" && (
            <form
              className="space-y-2 max-w-sm"
              onSubmit={(e) => {
                e.preventDefault();
                run(async () => {
                  if (mode === "regen") {
                    const r = await api.mfaBackupCodes(code.trim());
                    setCodes(r.backup_codes);
                  } else {
                    await api.mfaDisable(password, code.trim());
                    reset();
                    load();
                  }
                });
              }}
            >
              {mode === "disable" && (
                <input
                  type="password"
                  className="input"
                  placeholder="Password"
                  aria-label="Password"
                  autoComplete="current-password"
                  value={password}
                  onChange={(e) => setPassword(e.target.value)}
                  required
                />
              )}
              <input
                className="input tracking-widest"
                placeholder="Code from the app"
                aria-label="Code from the app"
                autoComplete="one-time-code"
                value={code}
                onChange={(e) => setCode(e.target.value)}
                required
                maxLength={16}
              />
              <div className="flex gap-2">
                <button type="submit" className="btn-primary text-sm" disabled={busy}>
                  {mode === "regen" ? "Make new codes" : "Turn off two-step sign-in"}
                </button>
                <button type="button" className="btn-ghost text-sm" onClick={reset}>
                  Cancel
                </button>
              </div>
            </form>
          )}
        </div>
      ) : setup ? (
        <form
          className="space-y-3"
          onSubmit={(e) => {
            e.preventDefault();
            run(async () => {
              const r = await api.mfaEnable(code.trim());
              setCodes(r.backup_codes);
            });
          }}
        >
          <div className="text-sm text-ink-200">
            1. Scan this with your authenticator app.
          </div>
          {/* eslint-disable-next-line @next/next/no-img-element */}
          <img
            alt="QR code for the authenticator app"
            className="bg-white rounded p-2 w-48 h-48"
            src={`data:image/svg+xml;charset=utf-8,${encodeURIComponent(setup.qr_svg)}`}
          />
          <details className="text-xs text-ink-400">
            <summary className="cursor-pointer pointer-coarse:py-3">Can't scan? Enter this key instead</summary>
            <div className="font-mono text-ink-200 break-all mt-1 select-all">{setup.secret}</div>
          </details>
          <div className="text-sm text-ink-200">2. Enter the 6-digit code it shows.</div>
          <div className="flex gap-2 max-w-sm">
            <input
              className="input tracking-widest"
              placeholder="123456"
              aria-label="6-digit code"
              inputMode="numeric"
              autoComplete="one-time-code"
              value={code}
              onChange={(e) => setCode(e.target.value)}
              required
              maxLength={8}
              autoFocus
            />
            <button type="submit" className="btn-primary shrink-0 text-sm" disabled={busy}>
              Turn on
            </button>
            <button type="button" className="btn-ghost shrink-0 text-sm" onClick={reset}>
              Cancel
            </button>
          </div>
          <div className="text-xs text-ink-400">
            Turning it on signs out every other browser and device.
          </div>
        </form>
      ) : (
        <div className="space-y-2">
          <div className="text-sm">
            <span className="inline-block rounded-full border border-amber-500/40 bg-amber-500/10 text-amber-300 px-2 py-0.5 text-xs mr-2">
              Off
            </span>
            Only the password protects this site.
          </div>
          <button
            className="btn-primary text-sm"
            disabled={busy}
            onClick={() => run(async () => setSetup(await api.mfaSetup()))}
          >
            Set up two-step sign-in
          </button>
        </div>
      )}

      {error && (
        <div className="text-sm text-accent mt-3" role="alert">
          {error}
        </div>
      )}

      <div className="border-t border-ink-800 mt-5 pt-4 flex flex-wrap items-center gap-3">
        <div className="text-sm text-ink-300">
          Active sign-ins: {status?.active_sessions ?? "…"}
        </div>
        <button
          className="btn-ghost text-sm"
          disabled={busy}
          onClick={() =>
            run(async () => {
              if (!confirm("Sign out every browser and device, including this one?")) return;
              await api.logoutAll();
              window.location.reload();
            })
          }
        >
          Sign out everywhere
        </button>
      </div>
    </section>
  );
}
