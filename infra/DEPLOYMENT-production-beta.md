# OwnChart — Production (Beta) Deployment & Operations Guide

**Environment:** Lapland (Hetzner Helsinki)  ·  **Public URL:** <https://app.ownchart.me>  ·  **Stood up:** 2026-07-12

This is the handoff doc for deploying, updating, and operating the OwnChart
**production (beta)** instance. "Multitenant" here means **one stack / one
Postgres serving many app users & tenants** — not per-tenant stacks.

> Audience: OwnChart dev/ops. Everything you need to ship a release and keep it
> healthy is here. No secret values are in this document.

---

## 1. Request path (how a browser reaches the app)

```
Browser
  │  https (edge TLS = Cloudflare cert)
  ▼
Cloudflare (proxied A record: app.ownchart.me)
  │  https to origin
  ▼
Hetzner WAN 65.21.16.177 : 443
  │  pfSense (vail) port-forward → DMZ
  ▼
NPM  (yllas 10.55.25.182)          ← TLS terminates here (Let's Encrypt cert, auto-renew)
  │  http → upstream
  ▼
web  (levi 10.55.20.10 : 8800)     ← Next.js; the ONLY published app port
  │  same-origin /api/* rewrite (web/next.config.mjs)
  ▼
api  (uvicorn : 8000, loopback)  ──►  postgres (pgvector)  +  redis
worker (arq)  ──────────────────────►  same DB/redis (background jobs)
```

Only `web:8800` is exposed on the app host. `api` binds to loopback
(`127.0.0.1:8801`); the browser reaches the API through the web container's
same-origin `/api/*` proxy. `postgres` and `redis` publish no host port at all
(§3).

---

## 2. Hosts

| Host | Role | Address | Specs | Notes |
|---|---|---|---|---|
| **levi** | App host (prod) | `10.55.20.10` (`levi.prod.dzsec.net`) | 4 vCPU / 16 GiB / 64 GiB | Debian 13 LXC · Docker 29.6.1 · Compose v5.3.1 · deploy dir `/home/administrator/ownchart` |
| **yllas** | Reverse proxy (DMZ) | `10.55.25.182` | 2 vCPU / 2 GiB | Nginx Proxy Manager — TLS + ingress. Admin UI on `:81` (internal only) |
| **ruka** | Staging (dev) | `10.55.26.25` (`ruka.dev.dzsec.net`) | 4 vCPU / 8 GiB / 64 GiB | Docker-ready, **idle** — provision a staging OwnChart here |

**SSH:** `administrator@levi.prod.dzsec.net` (from a machine on the DZsec
network). Passwordless sudo + Docker group.

> **Reachability:** since 2026-09-16 the Montana↔Lapland tunnel routes the
> PROD and DEV subnets (`10.55.20.0/24`, `10.55.26.0/24`), so `deploy.sh` can
> SSH to `levi` from a workstation on the DZsec network or the road-warrior VPN.
> If the tunnel is down, `deploy.sh` times out; fall back to running the compose
> commands **on levi directly** (via the Proxmox host:
> `ssh root@lapland.os.dzsec.net` → `pct exec 201 -- …`).

---

## 3. The stack (compose project `ownchart`, 5 services + one-shot `migrate`)

| Service | Image | Host port | Networks | Role |
|---|---|---|---|---|
| `web` | built from `web/Dockerfile` (Next.js) | **`0.0.0.0:8800`→3000** | `edge` | Public UI; proxies `/api/*` to `api` |
| `api` | built from `api/Dockerfile` (FastAPI/uvicorn) | `127.0.0.1:8801`→8000 | `edge`, `data` | REST API. Does **not** migrate on start |
| `migrate` | same image as `api` | none | `data` | One-shot `alembic upgrade head`, then exits. `api` and `worker` start only after it succeeds |
| `worker` | same image as `api` | none | `edge`, `data` | `arq` background worker (Claude vision extraction over PDFs, etc.) |
| `postgres` | `pgvector/pgvector:0.8.7-pg16-bookworm` | none | `data` | Primary DB (pgvector for embeddings) |
| `redis` | `redis:7.4.12-alpine` | none | `data` | arq job queue |

**Networks.** `edge` is a normal bridge network with a route out: `api` and
`worker` use it for Anthropic, EHR FHIR servers, Google and SMTP, and `web`
uses it to reach `api:8000`. `data` is `internal: true`: no route out, and the services that sit only on
it publish no port. `postgres`, `redis` and `migrate` are on `data` only, `api`
and `worker` are on both, and `web` is on `edge` only, so it has no path to
the database or the queue.

**Pinned images.** `postgres` and `redis` are pinned to the tag above plus a
multi-arch `@sha256:` digest (linux/amd64 + linux/arm64), and the base images
in `api/Dockerfile` (`ghcr.io/astral-sh/uv:0.9.30-python3.12-bookworm-slim`,
`python:3.12.16-slim-bookworm`) and `web/Dockerfile`
(`node:22.23.5-bookworm-slim`) the same way. Tag and digest are bumped
together, in the file; `infra/docker-compose.yml` and the Dockerfiles hold the
current values.

**Database access.** There is no host port for Postgres. On levi, from
`/home/administrator/ownchart`:

```sh
docker compose -f infra/docker-compose.yml --env-file infra/.env exec postgres psql -U ownchart ownchart
```

User and database are both `ownchart`, as `deploy.sh` writes them into
`infra/.env` on first deploy.

Compose files (`infra/`): `docker-compose.yml` (base, builds from source),
`docker-compose.images.yml` (additive override pinning published GHCR images
for api/worker/migrate/web; postgres and redis come from the base file),
`docker-compose.demo.yml` (demo mode — not used here).

---

## 4. Deploying a release

### 4a. Current method — source build via `infra/deploy.sh`

The repo ships `infra/deploy.sh`. It ships one committed git ref
(`git archive` of `--ref`, default `HEAD`; it refuses a dirty working tree),
rsyncs it to the host, then on the host:

1. builds the images (skipped with `--no-build`);
2. takes a verified `pg_dump` (`infra/pre-deploy-backup.sh`) into
   `data/backups/pre-deploy-<UTC stamp>.dump`, keeping the newest 14
   (`OWNCHART_BACKUP_KEEP`) and deleting any older than 30 days
   (`OWNCHART_BACKUP_MAX_AGE_DAYS`); with `OWNCHART_BACKUP_AGE_RECIPIENT`
   set in the host's `infra/.env` the dump is age-encrypted to
   `pre-deploy-<UTC stamp>.dump.age` instead;
3. starts `postgres` alone (`up -d --wait postgres`; compose recreates it
   only when its image, config or networks changed), then runs
   `alembic upgrade head` in the one-shot `migrate` container;
4. `docker compose up -d` rolls out api/worker/web and writes `DEPLOYED.json`
   (SHA, ref, target, time) plus a line in `DEPLOY_HISTORY.jsonl`;
5. runs the post-deploy smoke checks (`/readyz`, alembic current == head,
   web `/login` 200).

A failure in steps 1–3 stops the deploy with the old containers still
serving, with one exception: if step 3 recreated `postgres` on a new network,
the old api and worker keep running but cannot reach the database until a
deploy completes (web still serves pages; `/api/*` fails). A failure in 4–5 leaves the new containers in place; the
pre-deploy dump is the restore point (§6).

**First deploy with the `edge`/`data` network split (ownchart#47).** No manual
`--down` is needed: since ownchart#103, step 3 recreates `postgres` on the
internal `data` network after the pre-deploy backup, and the database survives
because `data/postgres` is a bind mount. From that recreate until step 4 rolls
out the new containers, the old api and worker cannot reach Postgres, so
`/api/*` returns errors for the length of the migration. The network move
happens once, on the first deploy that carries #47. Later deploys recreate
`postgres` only when its image or config changes (a digest bump, for example);
that is a short database restart on the same network, and the old api and
worker reconnect. If the migration fails in that window, deploy.sh
stops and prints:

```
❌ Migration failed. Deploy aborted; api/worker/web were not rolled out.
   postgres may have been recreated with the new compose config; if the old
   containers cannot reach it, fix the cause and rerun the deploy. To go back to
   a ref older than the data network (ownchart#47), run --down first (with the same
   --target), then deploy it.
   The pre-deploy dump is in data/backups/ on the host if the schema needs restoring.
```

So either fix the cause and rerun the same deploy, or roll back to a pre-#47
ref:

```sh
bash infra/deploy.sh --target levi --down
bash infra/deploy.sh --target levi --ref <previous tag>
```

`--down` stops the whole stack, so the site is down until the second command
finishes.

**levi is a named target.** Give it its own block in `infra/deploy.env`
(gitignored; template `infra/deploy.env.example`). Do not repoint the legacy
`OWNCHART_DEPLOY_*` block at levi: with `--target levi`, deploy.sh reads only
`OWNCHART_LEVI_*` and never falls back to another block, so a typo cannot ship
to the wrong host.

```sh
OWNCHART_LEVI_USER=administrator
OWNCHART_LEVI_HOST=levi.prod.dzsec.net      # 10.55.20.10
OWNCHART_LEVI_DIR=/home/administrator/ownchart
OWNCHART_LEVI_PUBLIC_BASE_URL=https://app.ownchart.me
OWNCHART_LEVI_SMTP_PASSWORD=<mailcow app password>  # optional; unset keeps the host's value
```

Keep `OWNCHART_DEFAULT_TARGET=personal` so a bare `bash infra/deploy.sh`
never lands on levi. (With no default and levi as the only block, a bare
deploy goes to levi.) The resolved target is printed
before anything runs.

Provide the Anthropic key in `Working Docs/anthropic_dev_key.txt` (deploy.sh
reads it and refreshes the remote key each run; the same file goes to every
target). Then:

```sh
bash infra/deploy.sh --target levi --ref v0.x.y-beta   # full deploy of a release tag
bash infra/deploy.sh --target levi --ref v0.x.y-beta --dry-run   # show what rsync would change, then stop
bash infra/deploy.sh --target levi --ref v0.x.y-beta --no-build  # rsync + backup + migrate + up, no image rebuild
bash infra/deploy.sh --target levi --logs              # tail remote logs
bash infra/deploy.sh --target levi --down              # stop stack (data preserved)
```

`--no-build` still backs up, migrates and restarts; it only reuses the images
already on the host, so the running api/worker/web/migrate code can be older
than the ref you shipped. Use it when only files outside the images changed
(compose files, deploy scripts); the `DEPLOYED.json` record then says
`images_built: false`.

`deploy.sh` **preserves the remote `infra/.env` on subsequent runs** — the
Postgres password, session secret, and token DEK stay stable (see §5). On each
run it refreshes the Anthropic key when the key file is present, writes the SMTP password only when
`OWNCHART_LEVI_SMTP_PASSWORD` is set, and adds `OWNCHART_TOKEN_DEK` /
`OWNCHART_AUTO_EXPORT_TOKEN` only if they are missing.

### 4b. Recommended — prebuilt images (for CI/CD)

`docker-compose.images.yml` pins `ghcr.io/nickpdawson/ownchart-{api,web}`.

**How the images are produced.** `.github/workflows/release.yml` builds and
pushes on any `v*` tag, but only after a **fail-closed pipeline**:

1. **CI gate** — the workflow refuses to publish unless the CI workflow
   (`api-tests` + `web-build` + `dep-audit`) went **green on the exact tagged
   commit**. Tagging a commit that never passed CI on `dev`/`main` fails the
   release. (So the release flow is: land on `dev` → CI green → merge/ff to
   `main` → tag.)
2. **Multi-arch** — images are built for `linux/amd64` **and** `linux/arm64`.
3. **Supply-chain metadata** — each image carries an **SBOM** and **max
   provenance**, plus a signed **build-provenance attestation** pushed to the
   registry.
4. **Trivy scan** — the pushed image is scanned by digest; the moving `latest`
   tag is promoted **only after** it passes (fixable CRITICAL/HIGH fail the
   run). A scan failure leaves `latest` on the previous release.

**Deploying (tag or digest).** Two flows — see the header of
`infra/docker-compose.images.yml` for the copy-paste commands:

- **By tag** (simple): `export OWNCHART_IMAGE_TAG=v0.x.y` then `pull` + `up -d`
  with the two compose files.
- **By digest** (reproducible, recommended for prod): resolve the digest,
  optionally verify provenance, then pin `OWNCHART_API_REF` / `OWNCHART_WEB_REF`:
  ```sh
  # resolve the digest behind a tag
  docker buildx imagetools inspect ghcr.io/nickpdawson/ownchart-api:v0.x.y

  # verify the signed provenance attestation BEFORE trusting the digest
  gh attestation verify \
    oci://ghcr.io/nickpdawson/ownchart-api@sha256:<digest> \
    --repo nickpdawson/ownchart

  # pin + deploy (api, worker and migrate share the api image; refs default to the tag flow when unset)
  export OWNCHART_API_REF="@sha256:<api-digest>"
  export OWNCHART_WEB_REF="@sha256:<web-digest>"
  docker compose -f infra/docker-compose.yml -f infra/docker-compose.images.yml \
    --env-file infra/.env pull
  docker compose -f infra/docker-compose.yml -f infra/docker-compose.images.yml \
    --env-file infra/.env up -d
  ```

> **⚠️ OPERATOR TODO — GHCR package visibility (blocks this path).** The two
> GHCR packages are created **private** on first publish (pull returns
> `denied`), and this cannot be changed from the repo/CI — it's a
> **Packages settings** action on GitHub. Either:
>   1. Make `ownchart-api` and `ownchart-web` **public** (repo → Packages →
>      each package → *Package settings* → *Change visibility* → Public), **or**
>   2. Keep them private and `docker login ghcr.io` on **levi** with a
>      read-scoped (`read:packages`) PAT so `docker compose pull` can authenticate.
>
> Until one of these is done, only the source-build path (§4a) works.

Wiring `.github/workflows/release.yml` to a deploy step on levi would give you
push-to-tag deploys with no on-host build. **Recommended next step.**

---

## 5. Configuration & secrets — `infra/.env` on levi (mode 600)

| Variable | Source | Notes |
|---|---|---|
| `POSTGRES_PASSWORD` | **generated once** | Tied to the data volume — **never regenerate** or you lock out the DB |
| `SESSION_SECRET` | **generated once** | Regenerating invalidates all sessions |
| `OWNCHART_TOKEN_DEK` | **generated once** | Encrypts OAuth/provider tokens at rest — **losing it invalidates every connected provider**. Back this up. |
| `OWNCHART_AUTO_EXPORT_TOKEN` | generated once | Bearer for the iOS Health Auto Export push; rotating it means reconfiguring the app |
| `ANTHROPIC_API_KEY` | operator | Required for extraction/chat features |
| `OWNCHART_SMTP_PASSWORD` | operator | mailcow @ ownchart.me; non-secret SMTP host/from live in `infra/config.yaml` |
| `OWNCHART_EPIC_/ATHENA_/MODMED_/CERNER_/GOOGLE_CALENDAR_*` | operator | Set per connector as you enable each; unset → that connector returns 503 (fails closed) |
| `OWNCHART_ENV` | fixed `prod` | |
| `OWNCHART_PUBLIC_BASE_URL` | fixed `https://app.ownchart.me` | Used for OAuth redirects, email links |
| `ANTHROPIC_DEFAULT_MODEL` / `ANTHROPIC_VISION_MODEL` | config | Currently **`claude-opus-4-7`** |

> **Model note:** the current-latest Claude models are **Opus 4.8**
> (`claude-opus-4-8`), **Sonnet 5** (`claude-sonnet-5`), and Haiku 4.5. To move
> off `claude-opus-4-7`, just change `ANTHROPIC_DEFAULT_MODEL` /
> `ANTHROPIC_VISION_MODEL` in `.env` and redeploy — no code change. Consider
> `claude-opus-4-8` (quality) or `claude-sonnet-5` (cost/latency) for the beta.

`deploy.sh` handles generation + preservation of the "generated once" values.
**Do not hand-edit them.** Keep an offline backup of `OWNCHART_TOKEN_DEK`.

---

## 6. Database & migrations

- Postgres 16 + pgvector (`pgvector/pgvector:0.8.7-pg16-bookworm`, digest-pinned); data bind-mounted at `.../data/postgres`. No host port: use `docker compose ... exec postgres` (§3).
- Migrations run only in the one-shot `migrate` service: `deploy.sh` runs it
  after the pre-deploy backup, and a plain `docker compose up -d` runs it before
  `api`/`worker` start. Restarting `api` never changes the schema. Repo head as
  of 2026-12-06: **`0057`** (check the live one with
  `docker compose -f infra/docker-compose.yml --env-file infra/.env run --rm -T --no-deps migrate alembic current`).
- App file data under `.../data/{evidence,renders,exports,backups,model_runs,directories}`.
- Migrations are **forward-only** — coordinate any schema-breaking change with the deploy; there's no auto-downgrade.
- Every `deploy.sh` run writes a verified pre-deploy dump to
  `data/backups/pre-deploy-<UTC stamp>.dump` (custom format) and keeps the
  newest 14, deleting any older than 30 days. Both limits and optional age
  encryption are set in the host's `infra/.env` (`OWNCHART_BACKUP_KEEP` is
  read on the workstation; `OWNCHART_BACKUP_MAX_AGE_DAYS` and
  `OWNCHART_BACKUP_AGE_RECIPIENT` on the host — see the header of
  `infra/pre-deploy-backup.sh`). These live on the same disk as the database. **Nightly off-host
  backups are still NOT configured** (see §9). This is the top gap for a
  prod-beta.

### Restoring a pre-deploy dump

Use this when a migration or release broke the data and you need the database
as it was just before that deploy. Run on levi from `/home/administrator/ownchart`,
in bash (`bash -l` first if your login shell is zsh). It replaces the whole
database; anything written since the dump is lost.

**Pick the dump by schema, not by age.** If a failed deploy was re-run, the
newest dumps were taken after the first run had already migrated, so they hold
the new schema. Restoring one of those and redeploying the old tag fails at
`migrate` with the app already stopped. Check each candidate's revision and use
the newest dump whose revision equals the previous release's head
(`git ls-tree --name-only <previous tag> api/alembic/versions/ | tail -n 1` on
your workstation; the revision is that file name without `.py`).

If the dumps are encrypted (`*.dump.age`), decrypt the one you want first,
with the private key you keep off the host, into a file only you can read,
and delete the plaintext when the restore is done:
`(umask 077; age -d -i ~/ownchart-backup-key.txt data/backups/pre-deploy-<UTC stamp>.dump.age > data/backups/restore.dump)`.
The listing loop below then works on the decrypted file.

```bash
dc() { docker compose -f infra/docker-compose.yml --env-file infra/.env "$@"; }

# 0. list recent dumps with the alembic revision each one holds
for f in $(ls -1 data/backups/pre-deploy-*.dump | tail -n 5); do
  printf '%s  ' "$f"
  dc exec -T postgres pg_restore -f - --data-only -t alembic_version < "$f" | grep -E '^[0-9]{4}_' || echo '(no alembic_version)'
done
DUMP=data/backups/pre-deploy-<UTC stamp>.dump        # the one at the previous release's head

# 1. stop everything that talks to the database or its job queue
dc stop web worker api

# 2. recreate the database empty and restore into it
dc exec -T postgres sh -c 'dropdb -U "$POSTGRES_USER" --if-exists --force "$POSTGRES_DB" && createdb -U "$POSTGRES_USER" "$POSTGRES_DB"'
dc exec -T postgres sh -c 'pg_restore -U "$POSTGRES_USER" -d "$POSTGRES_DB" --single-transaction --exit-on-error' < "$DUMP"
```

3. Redeploy the release that matches the restored schema from your
   workstation: `bash infra/deploy.sh --target levi --ref <previous tag>`.
   Its migrate step is a no-op at that schema, and it takes a fresh dump of
   the restored database first. Starting the newer images against the older
   schema instead would make `migrate` upgrade it again.

Redis (arq job queue, rate-limit counters) is not restored. Jobs queued after
the dump was taken can refer to rows the restore removed; read
`dc logs worker` after step 3.

`infra/.env` (`POSTGRES_PASSWORD`, `OWNCHART_TOKEN_DEK`) must be the one that
was in place when the dump was taken; the dump does not contain it.

---

## 7. TLS / DNS / ingress

| Layer | Detail |
|---|---|
| DNS | `app.ownchart.me` → Cloudflare-**proxied** A record → `65.21.16.177` (Lapland WAN) |
| Edge TLS | Cloudflare edge cert (browser ↔ CF) |
| Origin TLS | Let's Encrypt cert **CN=app.ownchart.me** on NPM (yllas), issued via Cloudflare **dns-01**, **auto-renews**. CF↔origin is Full/strict. |
| Proxy host | NPM: `app.ownchart.me` → `http://10.55.20.10:8800`, SSL-forced, HTTP/2, **websockets enabled**, block-common-exploits on |
| Ingress FW | pfSense (vail) forwards WAN `:443` → `yllas:443` |
| NPM admin | `https://10.55.25.182:81` — credentials file on yllas at `/home/administrator/npm/npm-admin-credentials.txt` (root/admin only). Internal-only; not internet-exposed. |

Cert renewal uses a Cloudflare API token stored inside NPM (scoped Zone:DNS:Edit
+ Zone:Read for `ownchart.me`). If you rotate that token, update it on the NPM
cert or renewals will fail.

---

## 8. Operations (run on levi from `/home/administrator/ownchart` unless noted)

```sh
# health
curl -s localhost:8800/healthz                       # 200 expected
curl -sI https://app.ownchart.me/login               # public path, 200

# status / logs
docker compose -f infra/docker-compose.yml --env-file infra/.env ps
docker compose -f infra/docker-compose.yml --env-file infra/.env logs -f --tail=200

# restart one service
docker compose -f infra/docker-compose.yml --env-file infra/.env restart api    # or web|worker

# redeploy (from your workstation)
bash infra/deploy.sh --target levi --ref <tag>

# stop (keeps data)
bash infra/deploy.sh --target levi --down
```

**Rollback:** redeploy the previous ref (`bash infra/deploy.sh --target levi
--ref <previous tag>`) or the previous `OWNCHART_IMAGE_TAG` (images). Because
migrations are forward-only, a rollback that crosses a schema change needs the
database restored first (§6, "Restoring a pre-deploy dump"). An older image
cannot run against a newer schema: through `deploy.sh` the `migrate` step fails
on the unknown revision and the deploy stops with the current containers still
serving; through a plain `docker compose up -d` api/worker stay down.

---

## 9. Open items / recommendations (ranked)

1. **Backups (do first).** Pre-deploy dumps exist (§6) but stay on levi's own
   disk. Add a nightly `pg_dump` of the OwnChart DB + a copy of the
   `data/` file tree, pushed **off-host** (object storage or a Montana target —
   note the site's NFS to Montana is deliberately not used, it's too slow). A
   prod-beta should not run backup-less. Also snapshot/keep `OWNCHART_TOKEN_DEK`.
2. **CI deploy.** Publish the GHCR images publicly (or PAT) and add a deploy step
   on release tags → reproducible, build-free deploys to levi.
3. **Staging on ruka.** `ruka.dev.dzsec.net` (10.55.26.25) is provisioned and
   idle — run a staging OwnChart there to validate releases before levi.
4. **Model version.** Move off `claude-opus-4-7` to `claude-opus-4-8` /
   `claude-sonnet-5` as desired (§5) — `.env` only.
5. **Observability.** No app metrics / log shipping yet. Wire health + logs into
   monitoring (the site runs Zabbix; or an APM of your choice).
6. **Secret management.** Consider sourcing `.env` secrets from a manager
   (1Password/Vault) instead of on-host generation, to enable rotation.

---

## Appendix — quick facts

| Item | Value |
|---|---|
| Public URL | `https://app.ownchart.me` |
| App host (levi) | `10.55.20.10` · `levi.prod.dzsec.net` · deploy dir `/home/administrator/ownchart` |
| Proxy host (yllas) | `10.55.25.182` (NPM, TLS) |
| Staging host (ruka) | `10.55.26.25` · `ruka.dev.dzsec.net` |
| Public web port on levi | `8800` (→ container 3000) |
| Compose project | `ownchart` (`docker compose -f infra/docker-compose.yml --env-file infra/.env …`) |
| DB | Postgres 16 + pgvector (`pgvector/pgvector:0.8.7-pg16-bookworm`), no host port, internal `data` network; data at `data/postgres`; repo alembic head `0057` (2026-12-06) |
| Pre-deploy dumps | `data/backups/pre-deploy-<UTC stamp>.dump`, newest 14 kept |
| Deploy tool | `bash infra/deploy.sh --target levi --ref <tag>` (source build); `docker-compose.images.yml` (GHCR, currently private) |
| Ingress | Cloudflare (proxied) → WAN `65.21.16.177:443` → pfSense → NPM → `levi:8800` |
| TLS | LE cert on NPM via CF dns-01, auto-renew |
