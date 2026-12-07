#!/usr/bin/env node
// Browser accessibility acceptance check (ownchart#30, audit B3).
//
// Drives a local Chrome over the DevTools protocol (no npm deps) against
// a running OwnChart web server and checks, per route and viewport:
//   - no horizontal page overflow (scrollWidth <= innerWidth), with the
//     elements that stick out,
//   - a <main> landmark, one or more headings, a skip link that is the
//     first Tab stop and visibly focused,
//   - unlabeled controls and controls smaller than 24 CSS px (WCAG 2.2
//     2.5.8 minimum; inline text links are exempt),
// and runs keyboard checks on the mobile drawer, the evidence sheet and
// the page viewer: focus moves in, Tab stays in, Escape closes, focus
// returns to the opener.
//
// 200% zoom is emulated as half the CSS viewport at deviceScaleFactor 2
// (1280x800 at 200% = 640x400 CSS px), which is how browsers lay out a
// zoomed page.
//
// Usage:
//   OC_SESSION=<ownchart_session cookie> node web/scripts/a11y-check.mjs \
//     --base http://127.0.0.1:3930 [--chrome <path>] [--json out.json]
// The cookie is read from the environment so it does not show in `ps`.
// Without OC_SESSION only the signed-out routes are checked. A route that
// redirects elsewhere, or a keyboard check that cannot find its opener,
// counts as a failure unless --allow-skip is passed. Needs Node 22+ (global
// WebSocket).

import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, rmSync, writeFileSync, existsSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const args = Object.fromEntries(
  process.argv.slice(2).reduce((acc, a, i, all) => {
    if (a.startsWith("--")) acc.push([a.slice(2), all[i + 1]?.startsWith("--") ? "1" : all[i + 1]]);
    return acc;
  }, []),
);
const BASE = (args.base || "http://127.0.0.1:3000").replace(/\/$/, "");
const CHROME =
  args.chrome ||
  ["/Applications/Google Chrome.app/Contents/MacOS/Google Chrome", "/usr/bin/google-chrome", "/usr/bin/chromium"].find(
    (p) => existsSync(p),
  );
if (!CHROME) {
  console.error("No Chrome/Chromium found; pass --chrome <path>.");
  process.exit(2);
}

const VIEWPORTS = [
  { name: "desktop 1280x800", width: 1280, height: 800, dpr: 1, mobile: false },
  { name: "mobile 375x812", width: 375, height: 812, dpr: 2, mobile: true },
  // Tablet range (md, below lg), where the sidebar rail and main padding change.
  { name: "tablet 900x700", width: 900, height: 700, dpr: 1, mobile: false },
  { name: "zoom 200% (640x400)", width: 640, height: 400, dpr: 2, mobile: false },
];

const [DESKTOP, MOBILE, , ZOOM] = VIEWPORTS;

const PUBLIC_ROUTES = ["/login", "/setup", "/forgot-password", "/tos"];
const APP_ROUTES = [
  "/dashboard",
  "/chat",
  "/topics",
  "/timeline",
  "/sources",
  "/connectors",
  "/review",
  "/discover",
  "/settings",
  "/settings/export",
  "/settings/providers",
  "/settings/records",
  "/settings/calendar",
  "/no-such-page",
];

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

// --- minimal CDP client -------------------------------------------------
async function launch() {
  const dir = mkdtempSync(join(tmpdir(), "oc-a11y-"));
  let proc;
  try {
    return await start(dir, (p) => (proc = p));
  } catch (e) {
    proc?.kill("SIGKILL");
    rmSync(dir, { recursive: true, force: true });
    throw e;
  }
}

async function start(dir, track) {
  const proc = spawn(
    CHROME,
    [
      "--headless=new",
      "--remote-debugging-port=0",
      `--user-data-dir=${dir}`,
      "--no-first-run",
      "--no-default-browser-check",
      "--disable-extensions",
      "--hide-scrollbars",
      "about:blank",
    ],
    { stdio: "ignore" },
  );
  track(proc);
  let spawnError = null;
  proc.once("error", (e) => (spawnError = e));
  let port;
  for (let i = 0; i < 100 && !port; i++) {
    await sleep(100);
    if (spawnError) throw spawnError;
    try {
      port = readFileSync(join(dir, "DevToolsActivePort"), "utf8").split("\n")[0];
    } catch {
      /* not yet */
    }
  }
  if (!port) throw new Error("Chrome did not start");
  const targets = await (await fetch(`http://127.0.0.1:${port}/json/list`)).json();
  const page = targets.find((t) => t.type === "page");
  if (!page) throw new Error("Chrome has no page target");
  const ws = new WebSocket(page.webSocketDebuggerUrl);
  await new Promise((r, j) => {
    ws.onopen = r;
    ws.onerror = j;
  });
  let id = 0;
  const pending = new Map();
  const listeners = new Set();
  ws.onmessage = (m) => {
    const msg = JSON.parse(m.data);
    if (msg.id && pending.has(msg.id)) {
      const { resolve, reject } = pending.get(msg.id);
      pending.delete(msg.id);
      msg.error ? reject(new Error(msg.error.message)) : resolve(msg.result);
    } else if (msg.method) {
      for (const l of listeners) l(msg);
    }
  };
  const send = (method, params = {}) =>
    new Promise((resolve, reject) => {
      const n = ++id;
      pending.set(n, { resolve, reject });
      ws.send(JSON.stringify({ id: n, method, params }));
    });
  const close = async () => {
    try {
      ws.close();
    } catch {
      /* ignore */
    }
    const exited = new Promise((r) => proc.once("exit", r));
    proc.kill("SIGTERM");
    const done = await Promise.race([exited.then(() => true), sleep(3000).then(() => false)]);
    if (!done) {
      proc.kill("SIGKILL");
      await Promise.race([exited, sleep(2000)]);
    }
    // Chrome's helper processes can still be flushing the profile.
    rmSync(dir, { recursive: true, force: true, maxRetries: 10, retryDelay: 300 });
  };
  return { send, listeners, close };
}

async function evaluate(cdp, fn, ...fnArgs) {
  const expr = `(${fn.toString()})(...${JSON.stringify(fnArgs)})`;
  const r = await cdp.send("Runtime.evaluate", { expression: expr, returnByValue: true, awaitPromise: true });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.exception?.description || "eval failed");
  return r.result.value;
}

async function navigate(cdp, url) {
  const loaded = new Promise((resolve) => {
    const l = (msg) => {
      if (msg.method === "Page.loadEventFired") {
        cdp.listeners.delete(l);
        resolve();
      }
    };
    cdp.listeners.add(l);
    setTimeout(() => {
      cdp.listeners.delete(l);
      resolve();
    }, 20000);
  });
  await cdp.send("Page.navigate", { url });
  await loaded;
  // Client components fetch after hydration; give them a moment.
  await sleep(1800);
}

async function key(cdp, k, shift = false) {
  const map = {
    Tab: { code: "Tab", keyCode: 9 },
    Escape: { code: "Escape", keyCode: 27 },
    Enter: { code: "Enter", keyCode: 13 },
  };
  const { code, keyCode } = map[k];
  const base = { key: k, code, windowsVirtualKeyCode: keyCode, nativeVirtualKeyCode: keyCode, modifiers: shift ? 8 : 0 };
  // Enter needs a text payload or Chrome does not synthesize the click.
  const down = k === "Enter" ? { type: "keyDown", text: "\r", unmodifiedText: "\r" } : { type: "rawKeyDown" };
  await cdp.send("Input.dispatchKeyEvent", { ...down, ...base });
  await cdp.send("Input.dispatchKeyEvent", { type: "keyUp", ...base });
  await sleep(120);
}

async function setViewport(cdp, vp) {
  await cdp.send("Emulation.setDeviceMetricsOverride", {
    width: vp.width,
    height: vp.height,
    deviceScaleFactor: vp.dpr,
    mobile: vp.mobile,
  });
}

// --- in-page probes (serialized into the page) ---------------------------
function pageAudit() {
  const vw = window.innerWidth;
  const doc = document.documentElement;
  const out = { url: location.pathname + location.search, overflowPx: Math.max(0, doc.scrollWidth - vw) };
  // Elements whose box extends past the viewport and are not inside a
  // horizontally scrollable container (those are intentional).
  const clipsX = (el) => {
    for (let p = el.parentElement; p && p !== document.body; p = p.parentElement) {
      const s = getComputedStyle(p);
      if (["auto", "scroll", "hidden", "clip"].includes(s.overflowX)) return true;
    }
    return false;
  };
  const describe = (el) => {
    const cls = (el.className && typeof el.className === "string" ? el.className : "").split(/\s+/).slice(0, 4).join(".");
    const t = (el.textContent || "").trim().replace(/\s+/g, " ").slice(0, 40);
    return `${el.tagName.toLowerCase()}${el.id ? "#" + el.id : ""}${cls ? "." + cls : ""} "${t}"`;
  };
  const offenders = [];
  if (out.overflowPx > 0) {
    for (const el of document.body.querySelectorAll("*")) {
      const r = el.getBoundingClientRect();
      if (r.width === 0 || r.right <= vw + 1) continue;
      if (getComputedStyle(el).position === "fixed") continue;
      if (clipsX(el)) continue;
      // Report the outermost offender only.
      if (offenders.some((o) => o.el.contains(el))) continue;
      offenders.push({ el, right: Math.round(r.right) });
      if (offenders.length >= 8) break;
    }
  }
  out.offenders = offenders.map((o) => `${describe(o.el)} right=${o.right}`);
  out.main = document.querySelectorAll("main").length;
  out.mainId = document.querySelector("main")?.id || null;
  out.h1 = document.querySelectorAll("h1").length;
  out.headings = document.querySelectorAll("h1,h2,h3").length;
  const skip = document.querySelector('a[href="#main-content"]');
  out.skipLink = Boolean(skip);
  // Unlabeled controls.
  const nameOf = (el) => {
    if (el.getAttribute("aria-label")) return el.getAttribute("aria-label");
    const lb = el.getAttribute("aria-labelledby");
    if (lb) return lb.split(/\s+/).map((i) => document.getElementById(i)?.textContent || "").join(" ").trim();
    if (el.labels && el.labels.length) return Array.from(el.labels).map((l) => l.textContent).join(" ").trim();
    if (el.title) return el.title;
    if (["INPUT", "TEXTAREA", "SELECT"].includes(el.tagName)) return el.placeholder || "";
    return (el.textContent || "").trim() || Array.from(el.querySelectorAll("img[alt]")).map((i) => i.alt).join(" ");
  };
  const visible = (el) => {
    const r = el.getBoundingClientRect();
    return r.width > 0 && r.height > 0 && getComputedStyle(el).visibility !== "hidden";
  };
  const controls = Array.from(
    document.querySelectorAll('button, a[href], input:not([type="hidden"]), select, textarea, [role="button"]'),
  ).filter(visible);
  out.unlabeled = controls
    .filter((el) => !nameOf(el))
    .map(describe)
    .slice(0, 10);
  out.imgNoAlt = Array.from(document.querySelectorAll("img:not([alt])")).length;
  // Target size: WCAG 2.2 2.5.8 minimum is 24x24 CSS px; inline links in
  // a sentence are exempt, so only check buttons, form controls and
  // block-level links.
  // Spacing exception: an undersized target passes when a 24px circle
  // centred on it touches no other target and no other undersized
  // target's circle (centres closer than 24px).
  const rects = controls.map((el) => el.getBoundingClientRect());
  const small = rects.map((r) => r.width < 24 || r.height < 24);
  const crowded = (i) => {
    const r = rects[i];
    const cx = r.left + r.width / 2;
    const cy = r.top + r.height / 2;
    return rects.some((o, j) => {
      if (j === i || o.width === 0) return false;
      if (controls[j].contains(controls[i]) || controls[i].contains(controls[j])) return false;
      const dx = Math.max(o.left - cx, 0, cx - o.right);
      const dy = Math.max(o.top - cy, 0, cy - o.bottom);
      if (Math.hypot(dx, dy) < 12) return true;
      if (!small[j]) return false;
      const ox = o.left + o.width / 2;
      const oy = o.top + o.height / 2;
      return Math.hypot(ox - cx, oy - cy) < 24;
    });
  };
  out.smallTargets = controls
    .filter((el, i) => {
      if (el.tagName === "A" && getComputedStyle(el).display === "inline") return false;
      if (el.type === "checkbox" || el.type === "radio") return false; // label carries the target
      const r = rects[i];
      return (r.width < 24 || r.height < 24) && crowded(i);
    })
    .map((el) => {
      const r = el.getBoundingClientRect();
      return `${describe(el)} ${Math.round(r.width)}x${Math.round(r.height)}`;
    })
    .slice(0, 10);
  // Clipped text: fixed-height boxes whose content overflows vertically
  // with overflow hidden.
  out.clippedY = Array.from(document.body.querySelectorAll("*"))
    .filter((el) => {
      const s = getComputedStyle(el);
      if (s.overflowY !== "hidden" || el.scrollHeight <= el.clientHeight + 2) return false;
      if (s.webkitLineClamp && s.webkitLineClamp !== "none") return false;
      return visible(el) && (el.textContent || "").trim().length > 0;
    })
    .map(describe)
    .slice(0, 6);
  // Sticky/fixed bars taking more than half the viewport height.
  out.bigStickyBars = Array.from(document.body.querySelectorAll("*"))
    .filter((el) => {
      const s = getComputedStyle(el);
      if (s.position !== "sticky" && s.position !== "fixed") return false;
      const r = el.getBoundingClientRect();
      return r.height > window.innerHeight * 0.5 && r.width > window.innerWidth * 0.5 && !el.closest('[role="dialog"]');
    })
    .map(describe);
  return out;
}

function focusState() {
  const el = document.activeElement;
  if (!el || el === document.body) return { tag: "body" };
  const r = el.getBoundingClientRect();
  const s = getComputedStyle(el);
  const ring =
    (s.outlineStyle !== "none" && parseFloat(s.outlineWidth) > 0) || (s.boxShadow && s.boxShadow !== "none");
  return {
    tag: el.tagName.toLowerCase(),
    text: (el.getAttribute("aria-label") || el.textContent || "").trim().slice(0, 40),
    href: el.getAttribute("href"),
    inViewport: r.bottom > 0 && r.top < window.innerHeight && r.right > 0 && r.left < window.innerWidth && r.width > 0,
    ring,
    inDialog: Boolean(el.closest('[role="dialog"]')),
  };
}

// --- checks --------------------------------------------------------------
const results = { base: BASE, when: new Date().toISOString(), pages: [], keyboard: [], skipped: [] };
const problems = [];

async function auditRoutes(cdp, routes) {
  for (const vp of VIEWPORTS) {
    await setViewport(cdp, vp);
    for (const route of routes) {
      await navigate(cdp, BASE + route);
      const a = await evaluate(cdp, pageAudit);
      const landed = a.url.split("?")[0];
      // First Tab stop must be the skip link, visible, with a focus ring.
      await evaluate(cdp, () => {
        document.activeElement?.blur?.();
        window.scrollTo(0, 0);
      });
      await key(cdp, "Tab");
      a.firstTab = await evaluate(cdp, focusState);
      // Activating the skip link must move focus to <main>.
      if (a.firstTab.href === "#main-content") {
        await key(cdp, "Enter");
        a.skipTarget = await evaluate(cdp, () => document.activeElement?.id || document.activeElement?.tagName);
      }
      a.viewport = vp.name;
      a.route = route;
      results.pages.push(a);
      const issues = [];
      if (landed !== route.split("?")[0]) issues.push(`redirected to ${landed}; route not audited`);
      if (a.overflowPx > 0) issues.push(`horizontal overflow ${a.overflowPx}px: ${a.offenders.join("; ")}`);
      if (a.main !== 1) issues.push(`main landmarks=${a.main}`);
      if (a.mainId !== "main-content") issues.push(`main id=${a.mainId}`);
      if (!a.skipLink) issues.push("no skip link");
      if (a.firstTab.href !== "#main-content" || !a.firstTab.inViewport || !a.firstTab.ring)
        issues.push(`first Tab stop: ${JSON.stringify(a.firstTab)}`);
      if (a.firstTab.href === "#main-content" && a.skipTarget !== "main-content")
        issues.push(`skip link moved focus to ${a.skipTarget}`);
      if (a.headings === 0) issues.push("no headings");
      if (a.unlabeled.length) issues.push(`unlabeled: ${a.unlabeled.join("; ")}`);
      if (a.imgNoAlt) issues.push(`img without alt: ${a.imgNoAlt}`);
      if (a.smallTargets.length) issues.push(`targets <24px: ${a.smallTargets.join("; ")}`);
      if (a.clippedY.length) issues.push(`clipped text: ${a.clippedY.join("; ")}`);
      if (a.bigStickyBars.length) issues.push(`sticky >50% viewport: ${a.bigStickyBars.join("; ")}`);
      const line = `${issues.length ? "FAIL" : "ok  "} ${vp.name.padEnd(20)} ${a.url}`;
      console.log(line + (issues.length ? "\n       " + issues.join("\n       ") : ""));
      if (issues.length) problems.push({ route: a.url, viewport: vp.name, issues });
    }
  }
}

// Open a modal by activating `openerSel` with the keyboard, then check
// focus entry, Tab containment, Escape and focus return.
async function dialogCheck(cdp, name, route, openerSel, vp) {
  await setViewport(cdp, vp);
  await navigate(cdp, BASE + route);
  if (!openerSel) return dialogOpenOnLoad(cdp, name, route, vp);
  const found = await evaluate(cdp, (sel) => {
    const el = document.querySelector(sel);
    if (!el) return false;
    el.scrollIntoView({ block: "center" });
    el.focus();
    return document.activeElement === el;
  }, openerSel);
  const rec = { name, route, viewport: vp.name, ok: false, steps: [] };
  results.keyboard.push(rec);
  if (!found) {
    rec.steps.push(`opener ${openerSel} not found/focusable`);
    skip(`${name}: opener not found on ${route}`);
    return;
  }
  await key(cdp, "Enter");
  await sleep(1200);
  const opened = await evaluate(cdp, () => {
    const d = Array.from(document.querySelectorAll('[role="dialog"]')).pop();
    if (!d) return null;
    const ids = (d.getAttribute("aria-labelledby") || "").split(/\s+/);
    const label = d.getAttribute("aria-label") || ids.map((i) => document.getElementById(i)?.textContent || "").join(" ");
    return { modal: d.getAttribute("aria-modal"), label: label.trim().slice(0, 60) };
  });
  const f0 = await evaluate(cdp, focusState);
  rec.steps.push(`open: dialog=${JSON.stringify(opened)} focus=${JSON.stringify(f0)}`);
  let contained = Boolean(f0.inDialog);
  let ringMissing = 0;
  for (let i = 0; i < 25; i++) {
    await key(cdp, "Tab", i % 7 === 6);
    const f = await evaluate(cdp, focusState);
    if (!f.inDialog) contained = false;
    if (!f.ring) ringMissing++;
  }
  rec.steps.push(`25 Tab/Shift+Tab presses stayed inside: ${contained}; stops without focus ring: ${ringMissing}`);
  await key(cdp, "Escape");
  await sleep(500);
  const after = await evaluate(cdp, (sel) => ({
    dialogOpen: document.querySelectorAll('[role="dialog"]').length,
    returned: document.activeElement === document.querySelector(sel),
  }), openerSel);
  rec.steps.push(`Escape: dialogs left=${after.dialogOpen}, focus back on opener=${after.returned}`);
  rec.ok = Boolean(opened && opened.modal === "true" && opened.label && contained && !ringMissing && after.dialogOpen === 0 && after.returned);
  console.log(`${rec.ok ? "ok  " : "FAIL"} keyboard ${name} (${vp.name})\n       ${rec.steps.join("\n       ")}`);
  if (!rec.ok) problems.push({ route, viewport: vp.name, issues: [`${name}: ${rec.steps.join(" | ")}`] });
}

// The dialog is open from the URL itself (?fact=<id>): focus must land
// inside, Tab must stay inside, Escape must close it.
async function dialogOpenOnLoad(cdp, name, route, vp) {
  const rec = { name, route, viewport: vp.name, ok: false, steps: [] };
  results.keyboard.push(rec);
  await sleep(800);
  const opened = await evaluate(cdp, () => {
    const d = document.querySelector('[role="dialog"]');
    if (!d) return null;
    const ids = (d.getAttribute("aria-labelledby") || "").split(/\s+/);
    const label = d.getAttribute("aria-label") || ids.map((i) => document.getElementById(i)?.textContent || "").join(" ");
    return { modal: d.getAttribute("aria-modal"), label: label.trim().slice(0, 60) };
  });
  const f0 = await evaluate(cdp, focusState);
  rec.steps.push(`open from URL: dialog=${JSON.stringify(opened)} focus=${JSON.stringify(f0)}`);
  let contained = Boolean(f0.inDialog);
  let ringMissing = 0;
  for (let i = 0; i < 25; i++) {
    await key(cdp, "Tab", i % 7 === 6);
    const f = await evaluate(cdp, focusState);
    if (!f.inDialog) contained = false;
    if (!f.ring) ringMissing++;
  }
  rec.steps.push(`25 Tab/Shift+Tab presses stayed inside: ${contained}; stops without focus ring: ${ringMissing}`);
  await key(cdp, "Escape");
  await sleep(500);
  const left = await evaluate(cdp, () => ({ dialogs: document.querySelectorAll('[role="dialog"]').length, url: location.search }));
  rec.steps.push(`Escape: dialogs left=${left.dialogs}, query now "${left.url}"`);
  rec.ok = Boolean(opened && opened.modal === "true" && opened.label && contained && !ringMissing && left.dialogs === 0);
  console.log(`${rec.ok ? "ok  " : "FAIL"} keyboard ${name} (${vp.name})\n       ${rec.steps.join("\n       ")}`);
  if (!rec.ok) problems.push({ route, viewport: vp.name, issues: [`${name}: ${rec.steps.join(" | ")}`] });
}

function skip(msg) {
  console.log(`SKIP ${msg}`);
  results.skipped = [...(results.skipped || []), msg];
  if (!args["allow-skip"]) problems.push({ route: "-", viewport: "-", issues: [`skipped: ${msg}`] });
}

async function discover(cdp, route, pattern) {
  await navigate(cdp, BASE + route);
  return evaluate(cdp, (p) => {
    const re = new RegExp(p);
    const a = Array.from(document.querySelectorAll("a[href]")).find((x) => re.test(x.getAttribute("href")));
    return a ? a.getAttribute("href") : null;
  }, pattern);
}

const cdp = await launch();
try {
  await cdp.send("Page.enable");
  await cdp.send("Runtime.enable");
  await cdp.send("Network.enable");
  console.log(`# Signed-out routes against ${BASE}`);
  await auditRoutes(cdp, PUBLIC_ROUTES);
  const session = process.env.OC_SESSION;
  if (session) {
    await cdp.send("Network.setCookie", { name: "ownchart_session", value: session, url: BASE, httpOnly: true });
    await navigate(cdp, BASE + "/login");
    const me = await evaluate(cdp, async () => (await fetch("/api/auth/me", { credentials: "include" })).status);
    if (me !== 200) throw new Error(`OC_SESSION is not signed in (GET /api/auth/me -> ${me})`);
    await setViewport(cdp, DESKTOP);
    const extra = [];
    for (const [route, pat] of [
      ["/topics", "^/dossier/"],
      ["/sources", "^/sources/[0-9a-f-]{36}"],
      ["/chat", "^/chat/[0-9a-f-]{8}"],
      ["/timeline", "^/(events|episode)/"],
    ]) {
      const href = await discover(cdp, route, pat);
      if (href) extra.push(href);
    }
    console.log(`# Signed-in routes (discovered: ${extra.join(", ") || "none"})`);
    await auditRoutes(cdp, [...APP_ROUTES, ...extra]);

    console.log("# Keyboard: dialogs and drawers");
    await dialogCheck(cdp, "mobile navigation drawer", "/dashboard", 'button[aria-controls="mobile-nav-drawer"]', MOBILE);
    await dialogCheck(cdp, "mobile navigation drawer", "/timeline", 'button[aria-controls="mobile-nav-drawer"]', ZOOM);
    const factRoute = await (async () => {
      for (const r of ["/dashboard", ...extra.filter((e) => e.startsWith("/dossier/")), "/timeline"]) {
        const href = await discover(cdp, r, "[?&]fact=");
        if (href) return r;
      }
      return null;
    })();
    if (factRoute) {
      await dialogCheck(cdp, "evidence sheet", factRoute, 'a[href*="fact="]', DESKTOP);
      await dialogCheck(cdp, "evidence sheet", factRoute, 'a[href*="fact="]', MOBILE);
    } else {
      // No opener link on these pages: open the sheet from the URL.
      await navigate(cdp, BASE + "/timeline");
      const factId = await evaluate(cdp, async () => {
        const r = await fetch("/api/facts?limit=1", { credentials: "include" });
        const list = r.ok ? await r.json() : [];
        return list[0]?.id || null;
      });
      if (factId) {
        await dialogCheck(cdp, "evidence sheet", `/timeline?fact=${factId}`, null, DESKTOP);
        await dialogCheck(cdp, "evidence sheet", `/timeline?fact=${factId}`, null, MOBILE);
      } else {
        skip("evidence sheet: no fact available");
      }
    }
    // Pressing a Connections mode button must keep focus on it.
    await setViewport(cdp, MOBILE);
    await navigate(cdp, BASE + "/connectors");
    const before = await evaluate(cdp, () => {
      const b = Array.from(document.querySelectorAll("button[aria-pressed]")).find((x) => x.textContent.trim() === "athenahealth");
      b?.focus();
      return Boolean(b && document.activeElement === b);
    });
    if (!before) skip("connection method buttons not found on /connectors");
    else {
      await key(cdp, "Enter");
      const after = await evaluate(cdp, () => ({
        text: document.activeElement?.textContent?.trim(),
        pressed: document.activeElement?.getAttribute("aria-pressed"),
      }));
      const ok = after.text === "athenahealth" && after.pressed === "true";
      results.keyboard.push({ name: "connection method button keeps focus", route: "/connectors", ok, steps: [JSON.stringify(after)] });
      console.log(`${ok ? "ok  " : "FAIL"} keyboard connection method button keeps focus: ${JSON.stringify(after)}`);
      if (!ok) problems.push({ route: "/connectors", viewport: MOBILE.name, issues: [`mode button lost focus: ${JSON.stringify(after)}`] });
    }

    // The page viewer only exists on sources with rendered pages (PDFs).
    const pdf = await evaluate(cdp, async () => {
      const r = await fetch("/api/sources?limit=200", { credentials: "include" });
      const body = r.ok ? await r.json() : [];
      const list = Array.isArray(body) ? body : body.items || [];
      return list.find((x) => (x.kind || x.source_type) === "pdf")?.id || null;
    });
    if (pdf) await dialogCheck(cdp, "page viewer", `/sources/${pdf}`, "button[data-page-open]", DESKTOP);
    else skip("page viewer: no PDF source in this record");
  }
} finally {
  await cdp.close();
}

results.problems = problems;
if (args.json) writeFileSync(args.json, JSON.stringify(results, null, 2));
console.log(`\n${problems.length} problem(s) across ${results.pages.length} page checks and ${results.keyboard.length} keyboard checks.`);
process.exit(problems.length ? 1 : 0);
