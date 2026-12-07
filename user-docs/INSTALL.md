# Install / Deployment Guide

> OwnChart 0.1 alpha. Self-hosted only. Source-available under the
> [PolyForm Noncommercial License](https://polyformproject.org/licenses/noncommercial/1.0.0/).
> Read [RISK.md](./RISK.md) before pointing this at your own record.

This guide covers Docker Compose deployment on a single host. Reverse
proxy + TLS is a separate concern — see [REVERSE_PROXY.md](./REVERSE_PROXY.md).
Network exposure choices are in [NETWORK_ACCESS.md](./NETWORK_ACCESS.md).

## Prerequisites

- Linux host (Ubuntu 22.04+ or Debian 12+ are the tested baselines;
  macOS works for local trials, not recommended for the long-running
  instance). Disk-level encryption (LUKS, ZFS native, FileVault) is
  strongly recommended — OwnChart does not encrypt evidence at the
  application layer in 0.1.
- Docker Engine 24+ with the `compose` plugin.
- At least 4 GB RAM, 4 vCPU, 50 GB free disk to start. Evidence grows
  with what you ingest; FHIR + photos can comfortably hit hundreds of
  GB over a year of use.
- A reverse proxy (Nginx Proxy Manager, Caddy, nginx, Traefik) to
  terminate TLS. OwnChart does **not** terminate TLS itself.

## Services

`infra/docker-compose.yml` defines five long-running services and one
one-shot `migrate` service:

| Service | Image | Host port | Networks | Purpose |
|---|---|---|---|---|
| `web` | built from `web/Dockerfile` | **`0.0.0.0:8800`** (public) | `edge` | Next.js UI; same-origin `/api/*` rewrite to api |
| `api` | built from `api/Dockerfile` | `127.0.0.1:8801` (loopback) | `edge`, `data` | FastAPI |
| `migrate` | same image as `api` | none | `data` | Runs `alembic upgrade head` once, then exits |
| `worker` | same image as `api` | none | `edge`, `data` | Arq worker for long Claude-vision jobs |
| `postgres` | `pgvector/pgvector:0.8.7-pg16-bookworm` | none | `data` | application DB + pgvector + pg_trgm |
| `redis` | `redis:7.4.12-alpine` | none | `data` | arq queue |

Only **port 8800** is exposed beyond loopback. Front it with HTTPS.
`postgres` and `redis` publish no host port at all.

**Networks.** The compose file defines two networks. `edge` is a normal
bridge network with a route out: `api` and `worker` use it to call
Anthropic, EHR FHIR servers, Google and SMTP, and `web` uses it to reach
`api:8000`. `data` is marked `internal: true`, so it has no route out, and
the services that sit only on it publish no port. `postgres`, `redis` and the
one-shot `migrate` sit on `data` only; `api` and `worker` join both;
`web` is on `edge` only and has no path to the database or the queue.

**Pinned images.** The `postgres` and `redis` images are pinned to the
exact tag above plus a multi-arch `@sha256:` digest (linux/amd64 and
linux/arm64). The base images in `api/Dockerfile`
(`ghcr.io/astral-sh/uv:0.9.30-python3.12-bookworm-slim`,
`python:3.12.16-slim-bookworm`) and `web/Dockerfile`
(`node:22.23.5-bookworm-slim`) are pinned the same way. A `docker compose
pull` or rebuild never moves to a newer upstream image on its own; the
tag and digest change only through an edit to those files.
`infra/docker-compose.yml` and the two Dockerfiles hold the current
values.

### Database access

There is no host port for Postgres. Open `psql` inside the container:

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env exec postgres psql -U ownchart ownchart
```

If you changed `POSTGRES_USER` or `POSTGRES_DB` in `infra/.env`, use those
values instead of `ownchart`. Backups go through the same `exec` path (see
Backups below).

## Volumes

The compose file bind-mounts `../data/` (relative to `infra/`) into the
containers as `/data`. On a real deploy that means `/home/<you>/ownchart/data/`.
The `deploy.sh` script pre-creates these subdirectories so they are
owned by the host user (UID 1000), which matches the container UID:

```
data/
├── evidence/        # raw PDFs, page images, FHIR bundles, CCDA XML (content-addressed)
├── renders/         # derived previews
├── exports/         # user-initiated record exports
├── backups/         # operator-written DB dumps (you create these)
├── model_runs/      # raw LLM payload snapshots when audit-payloads is on
├── directories/     # vendor connector seed-derived directories
└── postgres/        # Postgres data dir (do not touch by hand)
```

The Postgres volume lives at `data/postgres/`. Do not delete it
casually — it holds the structured record (facts, episodes, audit
trail, OAuth tokens).

> **Container UID invariant.** The api and web containers run as UID
> 1000. On the host, the directories under `data/` must be owned by a
> UID-1000 user (typically the deploy user). The deploy script handles
> this; if you bootstrap by hand, run `mkdir -p data && sudo chown
> 1000:1000 data/` before first start.

## First-time setup

### 1. Clone and copy templates

```sh
git clone https://github.com/nickpdawson/OwnChart.git
cd OwnChart
cp infra/.env.example infra/.env
cp infra/config.example.yaml infra/config.yaml
```

### 2. Generate secrets in `infra/.env`

Edit `infra/.env`. The compose file refuses to start if any of these
are unset:

| Variable | How to generate | Notes |
|---|---|---|
| `POSTGRES_PASSWORD` | `tr -dc 'A-Za-z0-9_-' </dev/urandom \| head -c 32` | Tied to the Postgres data volume. Rotating it requires a Postgres `ALTER USER`. |
| `SESSION_SECRET` | `python -c "import secrets; print(secrets.token_urlsafe(48))"` | Rotating invalidates all sessions. |
| `OWNCHART_TOKEN_DEK` | `dd if=/dev/urandom bs=32 count=1 \| base64` | Encrypts stored OAuth refresh tokens. **Losing this invalidates every connected EHR.** Preserve across deploys; back it up offline. |

The `deploy.sh` helper script (for SSH-based deploys to a remote host)
generates all three the first time and preserves them across re-runs;
if you're running locally, generate them by hand.

Optional but useful:

| Variable | Purpose |
|---|---|
| `ANTHROPIC_API_KEY` | Default API key for LLM features. Users can also bring their own via `/settings/providers` (BYOK). |
| `OWNCHART_AUTO_EXPORT_TOKEN` | Bearer the [Health Auto Export](https://www.healthyapps.dev/) iOS app sends to `/api/auto-export/push`. Generate with `tr -dc 'A-Za-z0-9_-' </dev/urandom \| head -c 48`. When unset, the endpoint returns 503. |
| `OWNCHART_EPIC_CLIENT_ID` / `_SANDBOX` | Set once you register an Epic patient app. See [EPIC_SETUP.md](./EPIC_SETUP.md). |
| `OWNCHART_ATHENA_CLIENT_ID` | See [ATHENA_SETUP.md](./ATHENA_SETUP.md). |
| `OWNCHART_MODMED_CLIENT_ID` | See [MODMED_SETUP.md](./MODMED_SETUP.md). |
| `OWNCHART_CERNER_CLIENT_ID` | Set once you register an Oracle Health (Cerner) Patient app at <https://code-console.cerner.com>. Public client (PKCE), no secret. See [CERNER_SETUP.md](./CERNER_SETUP.md). |
| `OWNCHART_GOOGLE_CALENDAR_CLIENT_ID` / `_SECRET` / `_REDIRECT_URI` | Enable Google Calendar connect in Settings -> Calendar. This uses a Google OAuth Web client, not an API key. See [GOOGLE_CALENDAR_SETUP.md](./GOOGLE_CALENDAR_SETUP.md). |
| `OWNCHART_DEBUG_PAYLOADS=true` | Logs raw request/response bodies. PHI risk. Off by default. |

### 3. Set the public base URL

The instance's public URL is the load-bearing setting for OAuth
redirects. Set it in `infra/.env`:

```sh
OWNCHART_PUBLIC_BASE_URL=https://your-instance.example.com
```

This is the URL you point your reverse proxy at. It composes the
OAuth `redirect_uri` you register with each EHR vendor:
`https://your-instance.example.com/api/connectors/callback`. There is
**no `api.*` subdomain** — OwnChart serves API and UI from the same
host. (See [IOS_PARITY.md](./IOS_PARITY.md) for the single-origin
contract.)

> **Env wins.** `infra/config.yaml` has an `instance.public_base_url`
> field that's parsed at startup but **not consulted by any route in
> 0.1 alpha** — only the `OWNCHART_PUBLIC_BASE_URL` env var is read.
> Setting both is fine (the env var wins); setting only the YAML
> leaves the live setting unset. This may change in a future release;
> for alpha, treat the env var as the live setting.

The rest of `infra/config.example.yaml` covers `auth.session_max_age_days`,
`llm.default_model`, `ingest.max_attachment_bytes`, `ingest.max_pdf_pages`,
`ingest.vision_extraction_enabled`, and `privacy.debug_payloads_default`.
All values have defaults; the file is optional.

### 4. Start the stack

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env up -d --build
```

`up` first runs the one-shot `migrate` service (`alembic upgrade head`);
`api` and `worker` start only after it exits successfully. The `api`
container itself never migrates, so restarting it never changes the
schema. First-time build is 3–8 minutes depending on hardware.

Health-check:

```sh
curl -sf http://localhost:8800/healthz && echo OK
```

### 5. Create the owner account

The first account on a new instance is the owner (instance admin).
Creating it needs a one-time **setup token**. Without the token,
anyone who reached your server between "the stack is up" and "you
registered" could make themselves the owner.

How the token works:

- The `api` container creates a token each time it starts while the
  database has no users. Unless you pinned the token (see "Choose it
  yourself" below), every restart before you create the owner
  replaces the token, and the old one stops working.
- The token is printed once to the `api` log and written to
  `data/setup_token` (inside the container: `/data/setup_token`). The
  file has mode `0600` and belongs to UID 1000, the container user.
- It works once. As soon as the owner account exists, `api` deletes
  `data/setup_token`, and no new token is ever created on that
  database. Everyone after the owner joins through an invite (below).

#### Get the token

Use any one of these. All commands run from the repo root.

**From the log.** The line is JSON with the event
`setup_token_provisioned`; the token is the `setup_token` field.

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env logs api \
  | grep setup_token_provisioned | tail -n 1
```

If `api` has restarted since the stack came up, there is more than
one such line. Only the last one is valid. If a
`setup_token_file_write_failed` line follows it, that token does not
work (unless you pinned it): fix the `data/` ownership as shown in the
table further down, then restart `api`.

**From the file.**

```sh
cat data/setup_token
```

If your host user is not UID 1000, that fails with `Permission
denied`. Use `sudo cat data/setup_token`, or read it through the
container:

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env exec api cat /data/setup_token
```

**Choose it yourself.** For scripted installs you can set the token
ahead of time with `OWNCHART_SETUP_TOKEN`. The stock compose file
does not pass this variable to the `api` container, so putting it in
`infra/.env` alone does nothing. Add it with a second compose file:

1. Generate a value and add it to `infra/.env`:

   ```sh
   echo "OWNCHART_SETUP_TOKEN=$(tr -dc 'A-Za-z0-9_-' </dev/urandom | head -c 43)" >> infra/.env
   ```

2. Create `infra/docker-compose.setup.yml`:

   ```yaml
   services:
     api:
       environment:
         OWNCHART_SETUP_TOKEN: ${OWNCHART_SETUP_TOKEN:?set in infra/.env}
   ```

3. Start the stack with both files:

   ```sh
   docker compose -f infra/docker-compose.yml -f infra/docker-compose.setup.yml \
     --env-file infra/.env up -d --build
   ```

While the database has no users, `api` uses your value instead of a
random one (and still copies it to `data/setup_token`). Restarts keep
the same token. After you create the owner, the value stops working
but stays in the container's environment: delete the
`OWNCHART_SETUP_TOKEN` line from `infra/.env`, delete
`infra/docker-compose.setup.yml`, and run step 4's `up -d` command
again with only `infra/docker-compose.yml` so `api` is recreated
without it.

#### Use the token

Open `https://your-instance.example.com/setup`. For a local trial with
no proxy, open `http://localhost:8800/setup` and set `OWNCHART_ENV=dev`
in `infra/.env` first, so the session cookie works over plain HTTP.
The login page links to the same place: **Setting up this server?
Create the owner account.**

Paste the token, enter the owner email and a password (at least 8
characters), and click **Create owner account**. The page trims
spaces and line breaks around the token, so a sloppy copy still
works.

#### If the token is lost or rejected

Before the owner exists, you can always get a working token:

| Situation | What to do |
|---|---|
| The page says "That setup token isn't valid" | Copy the token again from the last `setup_token_provisioned` log line or from `data/setup_token` and retry. A token from before the latest `api` restart no longer works. |
| `data/setup_token` is gone or you can't find the log line | Restart `api` and read the new token: `docker compose -f infra/docker-compose.yml --env-file infra/.env restart api`. With a pinned token, the same value comes back. |
| Log shows `setup_token_file_write_failed` | `data/` is not writable by UID 1000, often because Docker created it as root on first start. Without a pinned token, the token in the log does not work. Run `sudo chown 1000:1000 data/` (not `-R`: `data/postgres/` belongs to the Postgres container user), restart `api`, and use the new token. |
| The page says "Something went wrong" | Usually the password is shorter than 8 characters, or you hit the rate limit: 10 account-creation attempts per 5 minutes, counted per IP address and per email. Use a longer password, or wait 5 minutes and try again. |

After the owner exists there is no setup token and `/setup` cannot
create another owner. With the default
`auth.allow_self_registration: false` it answers "This server already
has an owner." To start over on a throwaway trial install,
stop the stack:

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env down
```

Then delete `data/postgres/`, which erases the whole database (you
may need `sudo`; the files belong to the Postgres container user).
Also delete `data/evidence/`, `data/renders/` and `data/exports/`, or
their files stay behind with no database rows pointing at them. The
next `up` starts with an empty database and a new token.

### 6. Invite other people

After the owner exists, new accounts need an invite. Invites are
single-use, stored hashed, and expire after 24 hours, 7 days or 30
days (you pick when you create one). Household and caregiver use is
described in [SHIPPED_VS_ROADMAP.md](./SHIPPED_VS_ROADMAP.md).

**Inviting a family member or caregiver.** Sign in as an owner.
Go to **Settings → Records → New invite**. Pick:

- the invitee's email,
- whether they're joining one of your existing records (you pick
  the role — viewer / caregiver / owner) or creating their own
  new record (role locks to owner),
- expiry window.

Click **Create invite** and you'll see a URL once. Copy it and
send it to the invitee. If SMTP is configured, OwnChart also emails
the link to them. The URL contains a token that lets them
register one new account against this invite; after that, the
URL stops working. If they don't accept before the expiry, or
you change your mind, click **Revoke** on the invite row.

**`auth.allow_self_registration`.** This knob in `config.yaml`
controls behavior of `POST /api/auth/register` calls that arrive
**without** an invite token, after the first user exists. Default
is `false`: register without invite → 403. If you set it to
`true`, registration without an invite is accepted, but the new
user lands with zero memberships and is routed to a "no records —
ask admin" recovery screen. That's almost never what you want; the
invite flow above is the recommended path.

## Backups

You back up two things. There is no built-in backup tool in 0.1.

### Postgres dump

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env \
  exec -T postgres pg_dump -U ownchart ownchart \
  | gzip > "data/backups/pg-$(date -u +%Y%m%dT%H%M%SZ).sql.gz"
```

Schedule daily via cron. Rotate to an encrypted destination off-host.

### Evidence directory

```sh
tar --create --gzip --file "data/backups/evidence-$(date -u +%Y%m%dT%H%M%SZ).tar.gz" \
  data/evidence
```

`data/evidence/` is content-addressed — every blob is named by its
SHA-256. Backing it up is a straightforward file copy.

### Restore drill (do this once)

Stand up a fresh Compose stack on another host. Restore the Postgres
dump, restore `data/evidence/`, copy `infra/.env` (specifically
`OWNCHART_TOKEN_DEK`), and log in. A known-correct source should
resolve, and a known-correct EHR connection should still be usable —
this is the test that proves the DEK is preserved.

## Updating

Take a Postgres dump first (see Backups): migrations are forward-only.

```sh
git pull
docker compose -f infra/docker-compose.yml --env-file infra/.env up -d --build
```

`up` runs the `migrate` service again before `api` and `worker` start;
migrations already applied are skipped. The first update that brings in
the `edge`/`data` network split recreates every container, `postgres`
and `redis` included. The database lives in the `data/postgres/` bind
mount, so the recreate keeps it. Read
`user-docs/RELEASE_NOTES_ALPHA.md` (or the next release's notes) for
anything operator-affecting before upgrading.

> **Don't destroy `infra/.env`.** It's gitignored and survives `git
> pull` — that's the correct behavior. Never run `git clean -fdx` in
> this tree; losing `OWNCHART_TOKEN_DEK` invalidates every connected
> EHR's stored OAuth refresh tokens (you'd have to re-authorize every
> provider connection). Back up `infra/.env` offline along with your
> Postgres dumps.

## Troubleshooting startup

| Symptom | Likely cause | Fix |
|---|---|---|
| `set in infra/.env` error on compose up | `POSTGRES_PASSWORD`, `SESSION_SECRET`, or `OWNCHART_TOKEN_DEK` unset or still placeholder | Edit `infra/.env`, generate the missing value, redo `up -d`. |
| `api` container restarts in a loop with `permission denied: '/data'` | Host `data/` not owned by UID 1000 | `sudo chown 1000:1000 data/`, then restart `api`. Skip `-R`: `data/postgres/` belongs to the Postgres container user. |
| `/setup` says the setup token isn't valid | Token from before the latest `api` restart, or a copy error | See "If the token is lost or rejected" under step 5. |
| Logins succeed in the UI but every subsequent request redirects to `/login` | Cookies marked `Secure` while you're testing over HTTP | Set `OWNCHART_ENV=dev` in `.env` and restart `api`. Flip back to `prod` once HTTPS is in front. |
| OAuth callbacks 4xx from the EHR | `OWNCHART_PUBLIC_BASE_URL` doesn't match what you registered with the vendor (the YAML `instance.public_base_url` is parsed but not consulted — only the env var is live in alpha) | Update `OWNCHART_PUBLIC_BASE_URL` in `infra/.env` so it matches the vendor registration byte-for-byte and restart the api container. |
| Photos / PDFs upload and 413 at the proxy | Reverse proxy body-size cap too low | See [REVERSE_PROXY.md](./REVERSE_PROXY.md): `client_max_body_size 200m;`. |
| EI runs forever, browser shows "thinking…" with no result | LLM call rate-limited or credit-balance exhausted | Check `model_runs` table for the latest row's error column; rotate `ANTHROPIC_API_KEY` or top up credits. |
| `arq` worker idle while extractions are stuck | Worker didn't start | `docker compose -f infra/docker-compose.yml --env-file infra/.env logs worker`; check redis connectivity. |

Logs:

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env logs -f --tail=200
# or for a single service:
docker compose -f infra/docker-compose.yml --env-file infra/.env logs -f api
```

## What to set up next

- TLS in front of port 8800: [REVERSE_PROXY.md](./REVERSE_PROXY.md).
- Decide on network exposure: [NETWORK_ACCESS.md](./NETWORK_ACCESS.md).
- Connect a record: [CONNECTORS.md](./CONNECTORS.md) (start here) →
  per-vendor guide.
- Add the iOS companion: [IOS_PARITY.md](./IOS_PARITY.md), TestFlight
  at <https://testflight.apple.com/join/z8QemcTe>.
- Understand the risk model before pointing this at your own record:
  [RISK.md](./RISK.md).
