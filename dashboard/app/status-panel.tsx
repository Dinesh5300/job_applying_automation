"use client";

import { useCallback, useEffect, useState } from "react";

type SafetyStatus = {
  dry_run: boolean;
  auto_submit_mode: string;
  auto_submit_probation_count: number;
  auto_submit_adapter_allowlist: string[];
  voice_enabled: boolean;
  automation_paused: boolean;
  daily_llm_cost_cap_usd: string;
};

type StatusResponse = {
  service: string;
  version: string;
  app_env: string;
  safety: SafetyStatus;
  thresholds: {
    telegram_alert_min_score: string;
    tailor_min_score: string;
    auto_submit_min_score: string;
  };
};

async function readErrorMessage(response: Response): Promise<string> {
  try {
    const payload = (await response.json()) as { error?: unknown };
    if (typeof payload.error === "string" && payload.error.length > 0) {
      return payload.error;
    }
  } catch {
    // Fall back to the HTTP status below when the body is not JSON.
  }
  return `API returned HTTP ${response.status}`;
}

function Flag({ label, value, tone }: { label: string; value: string; tone: "safe" | "warn" }) {
  return (
    <div className="flex items-center justify-between gap-4 rounded-lg border border-slate-800 bg-slate-900/60 px-4 py-3">
      <span className="text-sm text-slate-300">{label}</span>
      <span
        className={
          tone === "safe"
            ? "rounded-full bg-emerald-500/15 px-3 py-1 font-mono text-xs text-emerald-300"
            : "rounded-full bg-amber-500/15 px-3 py-1 font-mono text-xs text-amber-300"
        }
      >
        {value}
      </span>
    </div>
  );
}

export default function StatusPanel() {
  const [status, setStatus] = useState<StatusResponse | null>(null);
  const [error, setError] = useState<string | null>(null);
  const [loading, setLoading] = useState(true);

  const load = useCallback(async () => {
    setLoading(true);
    try {
      // Same-origin Route Handler bridges to the private FastAPI service.
      const response = await fetch("/api/status", { cache: "no-store" });
      if (!response.ok) {
        throw new Error(await readErrorMessage(response));
      }
      const payload = (await response.json()) as StatusResponse;
      setStatus(payload);
      setError(null);
    } catch (cause) {
      setError(cause instanceof Error ? cause.message : "Unable to reach the API");
      setStatus(null);
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  return (
    <section className="flex flex-col gap-4 rounded-2xl border border-slate-800 bg-slate-950/70 p-6 shadow-xl">
      <div className="flex items-center justify-between gap-4">
        <h2 className="text-lg font-semibold">Worker API status</h2>
        <button
          type="button"
          onClick={() => void load()}
          className="rounded-lg border border-slate-700 px-3 py-1.5 text-xs font-medium text-slate-200 transition hover:border-sky-500 hover:text-sky-300"
        >
          Refresh
        </button>
      </div>

      {loading && <p className="text-sm text-slate-400">Loading status…</p>}

      {error && !loading && (
        <p className="rounded-lg border border-rose-900 bg-rose-950/50 px-4 py-3 text-sm text-rose-200">
          Could not load API status: {error}
        </p>
      )}

      {status && !loading && (
        <>
          <p className="text-xs text-slate-400">
            {status.service} v{status.version} · env {status.app_env}
          </p>
          <div className="grid gap-2">
            <Flag
              label="DRY_RUN"
              value={String(status.safety.dry_run)}
              tone={status.safety.dry_run ? "safe" : "warn"}
            />
            <Flag
              label="AUTO_SUBMIT_MODE"
              value={status.safety.auto_submit_mode}
              tone={status.safety.auto_submit_mode === "off" ? "safe" : "warn"}
            />
            <Flag
              label="Auto-submit probation count"
              value={String(status.safety.auto_submit_probation_count)}
              tone="safe"
            />
            <Flag
              label="Allowlisted adapters"
              value={
                status.safety.auto_submit_adapter_allowlist.length === 0
                  ? "none"
                  : status.safety.auto_submit_adapter_allowlist.join(", ")
              }
              tone="safe"
            />
            <Flag
              label="VOICE_ENABLED"
              value={String(status.safety.voice_enabled)}
              tone={status.safety.voice_enabled ? "warn" : "safe"}
            />
            <Flag
              label="AUTOMATION_PAUSED"
              value={String(status.safety.automation_paused)}
              tone={status.safety.automation_paused ? "warn" : "safe"}
            />
            <Flag
              label="Daily LLM cost cap (USD)"
              value={status.safety.daily_llm_cost_cap_usd}
              tone="safe"
            />
          </div>
          <div className="grid grid-cols-3 gap-2 pt-2">
            <div className="rounded-lg border border-slate-800 p-3 text-center">
              <div className="font-mono text-lg text-sky-300">
                {status.thresholds.telegram_alert_min_score}
              </div>
              <div className="text-[11px] uppercase tracking-wide text-slate-500">
                Telegram alert
              </div>
            </div>
            <div className="rounded-lg border border-slate-800 p-3 text-center">
              <div className="font-mono text-lg text-sky-300">
                {status.thresholds.tailor_min_score}
              </div>
              <div className="text-[11px] uppercase tracking-wide text-slate-500">Tailor</div>
            </div>
            <div className="rounded-lg border border-slate-800 p-3 text-center">
              <div className="font-mono text-lg text-sky-300">
                {status.thresholds.auto_submit_min_score}
              </div>
              <div className="text-[11px] uppercase tracking-wide text-slate-500">
                Auto-submit
              </div>
            </div>
          </div>
        </>
      )}
    </section>
  );
}
