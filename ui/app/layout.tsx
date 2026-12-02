import type { Metadata } from "next";
import type React from "react";
import "./globals.css";

export const metadata: Metadata = {
  title: "Lead Desk — Sonnenfeld Energietechnik (demo)",
  description: "Inbound lead automation that does not fail silently: validated extraction, retries, dead letters, human review.",
};

export default function RootLayout({ children }: { children: React.ReactNode }) {
  return (
    <html lang="en" className="h-full antialiased">
      <body className="min-h-full">{children}</body>
    </html>
  );
}
