import type { Metadata } from "next";
import localFont from "next/font/local";
import "./globals.css";
import "./console.css";
import { AuthProvider } from "@/lib/auth-context";

// Kept in the repo: next/font/google downloads these during the build, and the
// image publish failed on 2026-12-20 when that step did not return them.
const sans = localFont({
  src: "./fonts/HankenGrotesk-latin.woff2",
  variable: "--font-sans",
  weight: "400 700",
});

const mono = localFont({
  src: "./fonts/JetBrainsMono-latin.woff2",
  variable: "--font-mono",
  weight: "400 600",
});

export const metadata: Metadata = {
  title: "Sentinel — reliability console",
  description: "Multi-agent SRE console — autonomous incident response for Kubernetes",
};

export default function RootLayout({
  children,
}: Readonly<{
  children: React.ReactNode;
}>) {
  return (
    <html lang="en">
      <body className={`${sans.variable} ${mono.variable}`}>
        <AuthProvider>{children}</AuthProvider>
      </body>
    </html>
  );
}
