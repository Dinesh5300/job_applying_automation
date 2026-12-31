import type { NextConfig } from "next";

// Docker/self-hosting uses the standalone server output; Vercel builds the
// Next.js service with its own default output handling.
const nextConfig: NextConfig = {
  ...(process.env.VERCEL ? {} : { output: "standalone" as const }),
  poweredByHeader: false,
};

export default nextConfig;
