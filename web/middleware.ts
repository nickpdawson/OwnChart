import { NextResponse, type NextRequest } from "next/server";

// Page CSP with a per-request script nonce (ownchart#125).
//
// Next 15 reads the nonce out of the Content-Security-Policy *request*
// header during dynamic rendering and stamps it on its own bootstrap and
// chunk <script> tags. The root layout opts every page into dynamic
// rendering for this reason: a prerendered page has no nonce and would be
// blocked. 'strict-dynamic' lets those nonce'd scripts load the rest of
// the app's chunks.
//
// style-src keeps 'unsafe-inline': React style={{}} attributes and Next's
// font/route-announcer styles need it, and inline CSS cannot run script.
//
// /api is excluded from the matcher on purpose. Next copies the request
// body for middleware and caps that copy at 10 MB
// (middlewareClientMaxBodySize), which would cut off uploads proxied to
// the api; next.config.mjs keeps a static CSP on /api instead.
function buildCsp(nonce: string, dev: boolean): string {
  const scriptSrc = [
    "'self'",
    `'nonce-${nonce}'`,
    "'strict-dynamic'",
    // React Refresh and Next's dev overlay evaluate code; never in prod.
    ...(dev ? ["'unsafe-eval'"] : []),
  ].join(" ");
  return [
    "default-src 'self'",
    `script-src ${scriptSrc}`,
    "style-src 'self' 'unsafe-inline'",
    "img-src 'self' data: blob:",
    "font-src 'self' data:",
    // ws: for the dev HMR socket; Safari does not match ws: against 'self'.
    `connect-src 'self'${dev ? " ws: wss:" : ""}`,
    "frame-ancestors 'none'",
    "object-src 'none'",
    "base-uri 'self'",
    "form-action 'self'",
  ].join("; ");
}

export function middleware(request: NextRequest) {
  const nonce = Buffer.from(crypto.randomUUID()).toString("base64");
  const csp = buildCsp(nonce, process.env.NODE_ENV === "development");

  const requestHeaders = new Headers(request.headers);
  requestHeaders.set("x-nonce", nonce);
  requestHeaders.set("Content-Security-Policy", csp);

  const response = NextResponse.next({ request: { headers: requestHeaders } });
  response.headers.set("Content-Security-Policy", csp);
  return response;
}

export const config = {
  matcher: [
    "/((?!api/|api$|healthz|readyz|_next/static|_next/image|favicon.ico).*)",
  ],
};
