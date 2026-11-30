# OwnChart — DevOps and issue tracking

How humans and agents (Claude Code, Codex) track work, branch, merge, deploy and release OwnChart. Modeled on `~/Development/TurnPro/DEVOPS.md`. Adopted 2026-11-30.

## System of record

| System | Location | Owns |
|---|---|---|
| GitLab CE (private) | `https://gitlab.dev.dzsec.net/shift-human/ownchart` (project ID 4) | Issues, milestones, board, journeys, Nick's decision queue |
| GitHub (public) | `github.com/nickpdawson/OwnChart` | Source for api/web/infra/docs, CI, GHCR images, release tags. Public: no PHI, no issues filed here |
| Gitea (private) | `ssh://git@git.dzsec.net:30009/ndawson/ownchart-ios` (move to `dzsec_get` when an org-scoped token is available) | iOS source (`OwnChartiOS/OwnChart`, gitignored in the main repo) |
| Working Docs | `Working Docs/` (gitignored, holds real PHI) | PHI-bearing scratch, legal drafts, App Review kits. Not a tracker any more |
| Logs | `docs/DEVELOPMENT_LOG.md` (gitignored) | Session narrative, newest first, with `ownchart#IID` references |

Why GitLab and not GitHub Issues: the GitHub repo is public, and OwnChart bugs are reported against real records. An issue body must still never quote PHI (describe the shape: "a pharmacy PDF with 7 COVID rows", never names, dates of birth or provider names), but a private tracker means a slip is not a publication.

Retire the per-milestone markdown trackers (`*_TRACKER_*.md`) once their open rows are filed. New work starts as an issue, never as a new tracker file.

## Board and labels

One `status/*` label per open issue.

| Column | Label | Meaning |
|---|---|---|
| Open | none | Backlog, not scheduled |
| Ready | `status/ready` | Scoped and unblocked; any worker may claim it |
| In Progress | `status/in-progress` | Claimed; the claim comment names agent, host, repo, branch |
| In Review | `status/in-review` | Branch pushed, CI green, tests listed; waiting on review and the integrator |
| Deploy QA | `status/deploy-qa` | Merged to `dev` and on crosscut; waiting on a live check on ownchart.dzsec.net |
| Device QA | `status/device-qa` | Needs Nick on a physical iPhone/iPad (TestFlight build named) |
| Blocked | `status/blocked` | Waiting on a linked issue, an external service or a Nick ruling |
| Closed | closed | Closing comment names commit SHA, deploy target(s), test evidence |

Priority: `P0/blocker` (blocks the active milestone's release or is a data-loss/security risk), `P1/high` (release gate), `P2/medium` (polish, test debt), `P3/later`.

Lanes:
- `lane/api` — FastAPI, SQLAlchemy, alembic, arq workers, prompts (`api/`).
- `lane/web` — Next.js (`web/`).
- `lane/ios` — Swift app (`ownchart-ios` on Gitea), HealthKit, TestFlight.
- `lane/infra` — compose, deploy scripts, CI, hosts (crosscut, discovery, levi, ruka), backups, monitoring.
- `lane/docs` — README, `user-docs/`, `site/`, public copy, PHI audit of anything published.
- `lane/release` — tags, GHCR, App Store Connect, release notes, legal drafts.
- `lane/nick` — needs Nick's ruling or a console action only he can take (ASC, Apple portal, Epic registration, legal sign-off, levi setup token). Assigned to `ndawson`.

Types: `type/bug`, `type/feature`, `type/gate`, `type/decision`, `type/devops`, `type/spike`, `type/journey`.

Extra flags: `security` (auth, tenant boundary, demo isolation, egress; needs a security-review pass before merge), `phi` (touches ingest/export/logging paths where PHI can leak), `doctrine` (touches Source Authority, citations, consent or scope claims; read the doctrine docs first).

## Journeys

A journey is a rollup issue labeled `type/journey`. Its description holds a checklist of child issues and the end-to-end acceptance walk. Agents never claim journeys; they work the children. The integrator ticks a journey only after walking it end to end on crosscut (and on device for iOS steps).

`python3 tools/oc_gitlab.py journeys` prints completion per journey.

| ID | Journey | State today | Rollup issue |
|---|---|---|---|
| J1 | Install and first owner: self-host with compose, setup token, owner account, consent, AI key | Shipped; no `ownchart doctor/backup/restore` CLI | #71 |
| J2 | Upload a scanned PDF/fax, get badged, cited facts | Shipped; vision extraction is a manual second step; event loop blocks on large PDFs | #72 |
| J3 | Connect a provider (Epic, Cerner, Athena, ModMed) and keep it connected | Shipped; Epic tokens expire hourly without a confidential client | #73 |
| J4 | Ask the record and get cited, scoped answers | Shipped; date-anchored and specialty retrieval unreleased on `beta-2`; claim-level citations open | #74 |
| J5 | Topics, timeline and corrections | Shipped; timeline aggregates ignore corrections | #75 |
| J6 | iOS pair, HealthKit scopes, backfill, ongoing sync, 401 → re-pair | Built; never device-accepted end to end; deletion sync is a stub | #76 |
| J7 | Export and leave: full export, account deletion | Shipped on web; export synchronous and unbounded; iOS deletion unverified | #77 |
| J8 | Caregiver / multi-person records and invites | Shipped on web; iOS record picker untested on device | #78 |
| J9 | Public demo visit: isolated per visitor, PHI-free, working Ask | Shipped; demo Anthropic key unverified (App Review 2.1(a)) | #79 |
| J10 | Hosted closed beta on app.ownchart.me: invite, sign up, use, get backed up | Not ready: no backups, no legal pages, no monitoring | #80 |
| J11 | App Store 1.0: submit and pass review | Blocked on device pass, ASC inputs, seeded reviewer account | #81 |
| J12 | Import a vaccination record (pharmacy PDF) and see it in OwnChart and, where Apple allows, in Apple Health | New; no immunization model, no PDF bucket, no HealthKit write path | #82 |

### J12 — vaccination record import (detail)

Trigger: a user downloads "Vaccination History" from CVS (one page, text layer, made by pdfmake; rows are vaccine group → date → source, where source is "CVS Pharmacy" or "Registry" (the state IIS); no lot numbers, no CVX codes, no dose numbers).

Acceptance walk:
1. Upload the PDF on web (Records → Upload) or from the iOS share sheet.
2. OwnChart recognizes a pharmacy immunization history and extracts one `immunization` fact per row with vaccine, CVX code (mapped), date, administering source (pharmacy vs state registry), each citing the page.
3. Rows that already exist from Epic FHIR `Immunization` or HealthKit `ImmunizationRecord` merge instead of duplicating; the source list on the fact shows both.
4. Records shows an Immunizations section; the timeline shows doses; Ask answers "when was my last tetanus shot?" with a citation, and says "no record" (not "you never had one") when absent.
5. Export emits FHIR `Immunization` resources, not procedures.
6. Apple Health: see #32. As far as the public HealthKit API goes through the iOS 26 SDK, apps can read clinical records (`HKClinicalRecord`, including immunizations) but cannot write them, and Apple Health only imports verifiable vaccination records as SMART Health Cards signed by a recognized issuer. OwnChart cannot sign for CVS. Unless the iOS 27 SDK changes that, the honest product is: OwnChart holds and cites the record, offers a FHIR export, and points the user to the issuer's own SMART Health Card (CVS issues one for COVID doses) for Apple Health/Wallet. The copy must say this plainly (doctrine: honest about scope).

Test data: a synthetic CVS-layout PDF generated in-tree (Avery Walker, invented dates). Never commit or attach a real vaccination PDF.

## Milestones

1. `M0 — Hygiene and tracker` (due 2026-12-04): tracker live 2026-11-30; iOS repo under version control, CI on every branch, gitignore gaps, dependabot triage, doc drift.
2. `M1 — Beta 3 release safety`: release the 5 unreleased `beta-2` commits through crosscut → demo → levi → `main`, with backup-before-migrate, failing smoke tests and lint/typecheck/migration gates in CI.
3. `M2 — Beta 3 records completeness`: vaccination import (J12), clinical-note extraction gap, audit residuals, web Home defects, acceptance scenarios as tests.
4. `M3 — Hosted closed beta (levi)`: Gate 0–3 items from `sol_20260720_selfhosted_hosted_review.md`: backups and restore drill, monitoring, legal pages, tenant matrix, Epic confidential client.
5. `M4 — iOS App Store 1.0`: device pass, ASC inputs, seeded reviewer account, screenshots, submission.
6. `M5 — Later`: Canonical Spine phase 2, CalDAV, local model provider, MCP bridge in the store build, OIDC/Sign in with Apple.

Release windows stay mechanics-only (substrate rule): when a milestone's release opens, only `P0` fixes merge.

## Roles

**Integrator** (one session at a time; Nick's "master agent"). The only actor that:
- merges into `dev`, fast-forwards `main`, tags, pushes tags;
- runs `infra/deploy.sh`, `infra/deploy-demo.sh` and the levi deploy;
- moves issues to `status/deploy-qa` and closes them;
- deletes merged remote branches and stale worktrees;
- writes the release entry in `docs/DEVELOPMENT_LOG.md`.

It does not write feature code. If a merge needs a code fix, it bounces the issue back to `status/in-progress` with a comment.

**Workers** (`ownchart-eng`, `ios-shipping-engineer`, `docs-site`, Codex). Claim one `status/ready` issue, work it on a branch in a worktree, push the branch, move to `status/in-review`. Never merge, never deploy, never tag, never touch NPM/Cloudflare/DNS/certs.

**Reviewer** (a second agent that did not write the change). Required for anything labeled `security`, `phi`, `doctrine`, any migration, and any change over ~200 lines. Posts verdict and findings on the issue.

**Nick** works `lane/nick` and `status/device-qa` in batches: `python3 tools/oc_gitlab.py nick-queue`. Engineering lanes never stall on an unrelated Nick item.

## Worker workflow

1. Read `.claude/CLAUDE.md`, the issue, the docs it cites, and the top of `docs/DEVELOPMENT_LOG.md`.
2. `python3 tools/oc_gitlab.py list --status ready --milestone M1` and pick one. Untracked work is not allowed: file the issue first (`oc_gitlab.py create`).
3. Claim before editing:
   ```bash
   python3 tools/oc_gitlab.py claim 24 --host ridge --repo ownchart --branch fix/24-timeline-corrections --agent claude
   ```
4. Branch from current `origin/dev`, in a worktree, never in the canonical checkout another session is using:
   ```bash
   git -C /Users/ndawson/Development/OwnChart fetch origin
   git -C /Users/ndawson/Development/OwnChart worktree add ../oc-work/24-timeline-corrections -b fix/24-timeline-corrections origin/dev
   ```
   Worktrees live in `~/Development/oc-work/` (not `/tmp`, not the Drive tree). iOS worktrees branch from `ownchart-ios` `origin/main`.
5. Commit: imperative, specific, area prefix as today (`api:`, `web:`, `infra:`, `ios:`, `docs:`), trailer `Refs: ownchart#24`. No amend, no force-push, no `--no-verify`.
6. Before handing off, run what CI runs plus the lane extras:
   ```bash
   uv --directory api run --frozen pytest -q          # 1,789 tests today; count must not drop
   uv --directory api run --frozen ruff check .
   npm --prefix web run lint && npm --prefix web run typecheck && npm --prefix web run build
   ```
   iOS: build and test on chamonix under `taskpolicy -b`, one simulator, `xcrun simctl shutdown all` after.
7. Push the branch to origin, wait for CI green on the tip, then:
   ```bash
   python3 tools/oc_gitlab.py move 24 in-review -m "fix/24-timeline-corrections at abc1234. CI green. pytest 1793 passed. Needs review: touches effective.py (doctrine)."
   ```
8. Remove your local worktree after pushing. The integrator deletes the remote branch after merge.

Branch names: `<type>/<iid>-<slug>`, type ∈ `feat|fix|ops|docs|spike`. No new long-lived milestone branches (`beta-2` was the last; see #4).

## Integrator workflow

1. Pick the oldest `status/in-review` issue with a review verdict (or none needed).
2. `git fetch origin`; confirm the branch is based on current `origin/dev` (`git merge-base --is-ancestor origin/dev <branch>`); if not, bounce it for a rebase-free merge of `origin/dev` into the branch by the worker.
3. Merge with `git merge --no-ff <branch>` into local `dev`, rerun the full suite, push `dev`.
4. Deploy crosscut (`bash infra/deploy.sh`), check `/readyz`, the alembic head and the changed surface; move to `status/deploy-qa` with SHA and evidence.
5. Close after the live check, or move to `status/device-qa` with the TestFlight build and exact steps for Nick.
6. Release (milestone end, PM approval per action):
   - backup tag + branch `backup/main-pre-<release>-<YYYYMMDD>`, pushed;
   - PHI/secrets scan of tracked files (`git grep` per substrate rules; never `Working Docs/`);
   - `git merge-base --is-ancestor main dev`, then fast-forward `main`;
   - tag `v0.1.0-beta3` (next channel name per Nick), push; `release.yml` builds, scans and publishes;
   - deploy order: crosscut → demo (discovery) → levi → announce. Record per-instance evidence (image digest, alembic head, readyz, headers) on the release issue.

## Hosts and deploy targets

| Instance | Host | Branch | How |
|---|---|---|---|
| ownchart.dzsec.net (personal, real PHI) | crosscut 10.15.25.25 `/opt/ownchart` | `dev` | `bash infra/deploy.sh` |
| demo.ownchart.me (public, synthetic) | discovery `/opt/ownchart-demo`, port 9988 | `main` | `bash infra/deploy-demo.sh` (needs `infra/.env.demo`) |
| app.ownchart.me (hosted beta) | levi 10.55.20.10 (Lapland CT 201) | release tag | `pct exec 201` path in `infra/DEPLOYMENT-production-beta.md`; becomes a tag-pinned image deploy under #45 |
| staging (idle) | ruka 10.55.26.25 | release candidate | not set up (#48) |

Never print `infra/deploy.env` (it holds the SMTP password) or `infra/.env*`. Maverick holds a leftover stack; it is not a deploy target.

## Issue template

```markdown
## Context and source
Doc, audit ID, tracker row or build where found. No PHI: describe shape, not content.

## Current state
Repro, failing SHA, or missing capability. File:line refs.

## Acceptance
- [ ] Verifiable outcome
- [ ] Tests (name them) / live check on crosscut / device step
- [ ] Review (if security, phi, doctrine, migration or >200 lines)

## Repo, host, dependencies
- Repo: ownchart (GitHub) | ownchart-ios (Gitea)
- Host: ridge | chamonix | crosscut | discovery | levi
- Blocked by: #IID
```
