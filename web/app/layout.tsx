import type { Metadata, Viewport } from "next";
import { Inter, Source_Serif_4 } from "next/font/google";
import { connection } from "next/server";
import "./globals.css";

// The tokens name Inter / Source Serif 4 but nothing loaded them, so
// browsers fell back to whatever matched (serif body copy in the audit's
// dark-mode screenshots). next/font self-hosts the files at build time:
// no request to Google at runtime, which is what PRIVACY.md promises.
const sans = Inter({
  subsets: ["latin"],
  display: "swap",
  variable: "--oc-font-sans",
});
const serif = Source_Serif_4({
  subsets: ["latin"],
  display: "swap",
  variable: "--oc-font-serif",
  weight: ["400", "600"],
});

export const metadata: Metadata = {
  title: "OwnChart",
  description: "Patient-owned longitudinal health intelligence.",
  robots: { index: false, follow: false },
};

export const viewport: Viewport = {
  width: "device-width",
  initialScale: 1,
  viewportFit: "cover",
  // Two themeColors so iOS / Android browser chrome blends with our
  // surface in both color schemes.
  themeColor: [
    { media: "(prefers-color-scheme: light)", color: "#fafaf6" },
    { media: "(prefers-color-scheme: dark)", color: "#0e1014" },
  ],
};

export default async function RootLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  // Render every page per request. middleware.ts puts a fresh nonce in the
  // CSP header and Next only applies it to its scripts when rendering
  // dynamically; a page prerendered at build time would carry no nonce and
  // the browser would block its scripts (ownchart#125).
  await connection();
  return (
    <html lang="en" className={`${sans.variable} ${serif.variable}`}>
      <body className="min-h-screen font-sans antialiased">
        {/* First Tab stop on every page. Each layout's <main> carries
            id="main-content"; on mobile this skips the top bar and menu
            button, on desktop the whole sidebar. */}
        <a href="#main-content" className="skip-link">
          Skip to main content
        </a>
        {children}
      </body>
    </html>
  );
}
