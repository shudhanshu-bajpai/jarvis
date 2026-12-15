# Jarvis — Next Steps

_Last reviewed: 15 Dec 2026 · Source of truth for scope: `JARVIS_Technical_Blueprint_and_Roadmap.docx`_

## Where the project stands

Jarvis is in **early Phase 0 (Foundation)**. The Node.js prototype (Express, Drive, Gemini chat, static UI) was removed in `427e633`. The current code is a FastAPI service in `server/` that does Gmail ingestion only.

| Area | Status |
|---|---|
| FastAPI app, `/health`, Vercel entrypoint (`app/server.py`) | ✅ Done |
| PostgreSQL pool with Supabase transaction-pooler support | ✅ Done |
| Gmail OAuth CLI (`app.gmail_auth`, `gmail.readonly`) | ✅ Done |
| Gmail watch registration CLI (`app.gmail_watch`) | ✅ Done |
| Authenticated Pub/Sub webhook (`/integrations/webhook/gmail-events`) | ✅ Done |
| Incremental history sync → `gmail_messages`, with 404 cursor recovery | ✅ Done |
| Manual sync endpoint (`POST /integrations/gmail/sync`) | ✅ Done |
| Webhook unit tests (7 passing) | ✅ Done |
| `dashboard/` frontend | ❌ Empty |
| Users, sessions, account ownership | ❌ Not started |
| Migrations (Alembic) | ❌ Inline `CREATE TABLE IF NOT EXISTS` only |
| Background worker / queue / scheduler | ❌ Not started |
| LLM classification, drafts, approvals, sending | ❌ Not started |
| Drive, Calendar, chat | ❌ Removed with Node prototype / not started |

---

## Known gaps in the current code

Fix these before building more on top of the current code.

1. **README is stale.** It still documents `npm install`, `npm start`, `src/db.js`, `/api/drive/files`, the Drive panel and the Gemini chat, none of which exist now.
2. **Sync runs inside the HTTP request.** The webhook calls `run_gmail_sync` synchronously. On Vercel this risks function timeouts, and Pub/Sub will redeliver on slow responses.
3. **The DB transaction stays open across Gmail API calls.** `sync_gmail_messages` holds an advisory transaction lock while fetching messages over the network. The blueprint says not to hold transactions across long network calls.
4. **Single global credential.** Credentials come from `token.json` or `GMAIL_REFRESH_TOKEN`. There is no notion of user or connected account, and the refresh token is unencrypted.
5. **Outgoing mail is skipped.** `store_message` drops `SENT`-only messages, so threads can't be fully reconstructed. Phase 1 needs those messages to decide whether a reply is still needed.
6. **No scheduled watch renewal or reconciliation.** You have to run `python -m app.gmail_watch` by hand every day. If you forget, push notifications stop silently.
7. **Thin test coverage.** `gmail_sync.py` (pagination, 404 recovery, lock contention, filtering) and `api/v1/gmail.py` have no tests.
8. **OAuth Testing-mode token expiry.** External apps in Testing get refresh tokens that expire after 7 days when they request Gmail scopes. Either publish the app or plan a reconnect flow.

---

## Phase 0 — Finish the foundation (≈1–2 weeks)

**Goal:** a logged-in user sees their connection status and can trigger a durable, read-only sync task from the UI.

### 0.1 Housekeeping (½ day)
- [ ] Rewrite `README.md` for the current FastAPI-only layout.
- [ ] Add `server/.env.example` listing every variable used (`DATABASE_URL`, `GOOGLE_CLIENT_ID`, `GOOGLE_CLIENT_SECRET`, `GMAIL_REFRESH_TOKEN`, `GMAIL_TOKEN_FILE`, `GMAIL_PUBSUB_TOPIC`, `GMAIL_PUBSUB_AUDIENCE`, `GMAIL_PUBSUB_SERVICE_ACCOUNT`, `GMAIL_SYNC_TOKEN`).
- [ ] Add `pytest`, `ruff` and `mypy` (or `pyright`) to dev requirements, plus a GitHub Actions CI workflow.
- [ ] Decide on the target layout (blueprint §14: `apps/api`, `apps/web`) or keep `server/` + `dashboard/`, and record the decision in `docs/decisions/`.

### 0.2 Migrations and core schema (1–2 days)
- [ ] Add SQLAlchemy + Alembic.
- [ ] First migration: carry over the existing `gmail_pubsub_events`, `gmail_sync_state` and `gmail_messages` tables.
- [ ] Add owner-scoped tables: `users`, `connected_accounts`, `oauth_credentials` (encrypted refresh token + key version), `events`, `outbox`, `tasks`, `audit_logs`.
- [ ] Add `user_id` / `account_id` to the Gmail tables, with composite FKs to block cross-owner references.
- [ ] Remove the `CREATE TABLE` calls from app startup.
- **Done when:** a fresh database migrates cleanly and the constraints reject duplicate ownership keys.

### 0.3 Identity and accounts (2–3 days)
- [ ] Add Google sign-in for Jarvis login, kept separate from Gmail integration consent.
- [ ] Use backend sessions (Secure, HttpOnly cookie) with CSRF protection on mutations.
- [ ] Add a web OAuth "Connect Gmail" flow that stores the encrypted token in `oauth_credentials`, replacing the `token.json` CLI for normal use.
- [ ] Add endpoints: `GET /v1/me`, `GET /v1/accounts`, `POST /v1/accounts/{id}/sync` (returns 202 + `task_id`, honours `Idempotency-Key`).
- [ ] Resolve the webhook's `emailAddress` to a `connected_account` instead of trusting it directly.
- **Done when:** a second test identity cannot see or sync the first identity's account.

### 0.4 Durable background work (2–3 days)
- [ ] Pick one queue: **Postgres task table with leases** (simplest, fits Vercel + Supabase) or Celery + Redis.
- [ ] Webhook: store the event and enqueue a `gmail.sync` task in one transaction, then return 200 immediately.
- [ ] Worker: claim the task with a lease, run the sync, and keep network I/O outside long DB transactions. Commit the cursor only after messages are saved.
- [ ] Scheduler: renew the watch daily, reconcile every 15 min, poll every 2 min in local dev, and requeue expired leases.
- [ ] Note: Vercel can't run long workers. Host the worker and scheduler elsewhere (Fly.io, Railway, Cloud Run) or use Vercel Cron for short jobs only.
- **Done when:** a synthetic task survives killing the worker and a duplicate delivery without creating duplicate rows.

### 0.5 Observability and tests (1–2 days)
- [ ] Structured JSON logs with `request_id`, `task_id` and `account_id`. Never log tokens or email bodies.
- [ ] Split health into `/health/live` and `/health/ready`.
- [ ] Tests for `gmail_sync`: pagination, 404 recovery, lock contention, DRAFT/SENT filtering, cursor commit ordering.
- [ ] Integration test against a disposable Postgres (Docker / testcontainers).

### 0.6 Minimal dashboard (2–3 days)
- [ ] Scaffold Next.js + TypeScript + Tailwind + shadcn/ui in `dashboard/`.
- [ ] Pages: login, Settings → Connected accounts (status, scopes, last sync, watch expiry), "Sync now" button with task status.
- [ ] Generate the TS client from the FastAPI OpenAPI schema.

---

## Phase 1 — Email intelligence MVP (≈3–5 weeks)

**Goal:** an incoming email shows up in the dashboard classified and prioritised, with a suggested reply. You can edit, regenerate, reject, or explicitly approve and send it, and every step is audited.

| # | Task | Done when |
|---|---|---|
| 1.1 | Bounded backfill (last 30 days) + history sync per account | Duplicate or out-of-order triggers never duplicate messages |
| 1.2 | Safe MIME → text, HTML sanitising, thread reconstruction **including SENT** | Multipart, forwarded and encoded-header messages render correctly in order |
| 1.3 | Rule pre-filter + Gemini structured classification/extraction (`email_classifications`) | Every category exists; each extracted fact links to evidence; uncertain results stay visible |
| 1.4 | Inbox UI: list, thread panel, priority/category filters, manual correction | Every label links to its source message and can be corrected |
| 1.5 | Grounded draft generation with missing-fact checks and prompt versioning | Salary, availability and qualifications are never invented |
| 1.6 | `drafts` / `draft_revisions` (immutable) / `approvals` with payload hash | Any change to recipients, body or attachments invalidates the earlier approval |
| 1.7 | Restricted send executor (`gmail.send`), RFC Message-ID, `unknown` state + reconciliation, kill switch | Double-clicks and crashes never cause duplicate sends; an uncertain send is never retried silently |
| 1.8 | Durable in-app notifications + SSE (`/v1/events/stream`) | Important unread notices appear exactly once after you come back online |
| 1.9 | Hosted push + daily watch renewal + reconciliation alerting | Dropped push notifications are recovered; you get an alert before the watch expires |
| 1.10 | Shadow mode (no sending), then a controlled send pilot | Release gates pass: 0 unauthorised sends, ≥95% important-mail recall, ≥90% response-needed precision |

**Before 1.3:** build a labelled evaluation set of 150–300 of your own emails (recruitment, interviews, newsletters, spam, long threads, prompt-injection samples).

**Scopes to add in Phase 1:** `gmail.send` (avoid `mail.google.com`). Add `gmail.compose` only if you want native Gmail drafts.

---

## Later phases (summary)

| Phase | Outcome | Est. |
|---|---|---|
| 2 Orchestration | Task-linked chat, capability registry, bounded plans, Activity timeline; decide on LangGraph with evidence | 1–2 wks |
| 3 Memory | Typed preferences with provenance/expiry, memory page, full-text retrieval (pgvector only if measured need) | 1–2 wks |
| 4 Integrations | Calendar read + approved writes, selected-file Drive (rebuild the removed Node Drive features), research tool, one MCP pilot | 2–4 wks |
| 5 Multi-agent | Two cross-domain workflows (recruiter email + calendar + reply; doc change + summary + notify) | 2–3 wks |
| 6 Hardening | Identity isolation, load tests, DR drills, runbooks, retention/deletion audit | 1–2 wks |

---

## Suggested order for the next 2 weeks

1. **Day 1:** README + `.env.example` + CI + dev tooling (0.1)
2. **Days 2–3:** Alembic + core schema; move the Gmail tables under accounts (0.2)
3. **Days 4–6:** Login, sessions, Connect Gmail web flow, encrypted credentials (0.3)
4. **Days 7–9:** Postgres task queue, worker, scheduler; webhook only enqueues (0.4)
5. **Day 10:** Logging + sync tests (0.5)
6. **Days 11–13:** Next.js dashboard with connected-accounts page (0.6)
7. **Day 14:** Start the labelled email evaluation set for Phase 1

## Open decisions

- [ ] Hosting for the worker and scheduler (Vercel alone isn't enough).
- [ ] Queue: Postgres leases vs Celery + Redis.
- [ ] Repo layout: `server/` + `dashboard/` vs `apps/api` + `apps/web`.
- [ ] Publish the OAuth app vs accept 7-day token expiry while in Testing.
- [ ] LLM provider for classification and drafting (Gemini was used before; evaluate on your labelled set).
- [ ] Email body storage: encrypt at rest (blueprint) vs plain JSONB as now.
