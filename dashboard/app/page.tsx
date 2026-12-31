import StatusPanel from "./status-panel";

export default function Home() {
  return (
    <main className="mx-auto flex max-w-3xl flex-col gap-6 px-6 py-12">
      <header className="flex flex-col gap-2">
        <p className="text-xs font-semibold uppercase tracking-widest text-sky-400">
          Phase 1 · Foundation
        </p>
        <h1 className="text-3xl font-bold tracking-tight">Job Applying Automation</h1>
        <p className="text-sm text-slate-400">
          Live view of the worker API and the safety flags that gate every submission.
          The full dashboard arrives in later phases.
        </p>
      </header>
      <StatusPanel />
      <footer className="text-xs text-slate-500">
        Safety flags can only be changed by the user and every change is written to the
        audit log.
      </footer>
    </main>
  );
}
