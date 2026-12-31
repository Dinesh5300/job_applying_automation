import { NextResponse } from "next/server";

export const dynamic = "force-dynamic";

function getApiBaseUrl(): string {
  // On Vercel, API_URL is injected at runtime by the dashboard -> api service binding.
  // Local `next dev` falls back to the host-mapped FastAPI port; Docker Compose sets
  // API_URL=http://api:8000 on the dashboard container.
  return (process.env.API_URL ?? "http://localhost:8000").replace(/\/+$/, "");
}

export async function GET() {
  try {
    const response = await fetch(`${getApiBaseUrl()}/api/v1/status`, {
      cache: "no-store",
      headers: { accept: "application/json" },
    });

    if (!response.ok) {
      return NextResponse.json(
        { error: `API returned HTTP ${response.status}` },
        { status: 502, headers: { "Cache-Control": "no-store" } },
      );
    }

    const payload: unknown = await response.json();
    return NextResponse.json(payload, {
      status: 200,
      headers: { "Cache-Control": "no-store" },
    });
  } catch {
    return NextResponse.json(
      { error: "API is unreachable" },
      { status: 503, headers: { "Cache-Control": "no-store" } },
    );
  }
}
