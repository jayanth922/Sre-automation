import type { NextConfig } from "next";

const nextConfig: NextConfig = {
  // The image runs `node server.js` from .next/standalone: a traced, minimal
  // node_modules instead of the full install.
  output: "standalone",
  poweredByHeader: false,
  experimental: {
    // proxy.ts forwards /api and /auth to the API through Next's proxy, whose
    // default timeout is 30s. Some operator calls wait on remote systems
    // synchronously (the settings page's connection checks probe every
    // configured integration), so allow them the API's own budget.
    proxyTimeout: 180000,
  },
  async headers() {
    return [
      {
        source: "/:path*",
        headers: [
          // The console carries approval and break-glass controls; it must
          // never render inside another site's frame.
          { key: "X-Frame-Options", value: "DENY" },
          { key: "Content-Security-Policy", value: "frame-ancestors 'none'" },
          { key: "X-Content-Type-Options", value: "nosniff" },
          { key: "Referrer-Policy", value: "same-origin" },
        ],
      },
    ];
  },
};

export default nextConfig;
