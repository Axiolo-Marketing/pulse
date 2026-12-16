# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## What this project is

Pulse is a mobile-first decision/validation tool. A consultant sends a single secure URL to a client; the client taps through a deck of pre-populated decision cards on their phone, confirms/corrects/uploads, and progress saves continuously. The operator manages engagements in `/admin/` and copies responses out as Markdown.

`SPEC.md` is the canonical product spec (data model, response-type semantics, Markdown export format, operator runbook). Visual-identity sections may lag the actual codebase tokens — the CSS in `src/styles/` is authoritative for brand.

The design document for the migration off Supabase to the current stack lives at `~/.claude/plans/now-that-you-know-inherited-allen.md`. It covers the **why** behind nearly every architectural choice. Read it before reopening anything load-bearing.

## Commands

Everything goes through Docker Compose at the project root. The Makefile is the canonical interface:

```bash
make dev                       # docker compose up --build
make down                      # docker compose down
make test                      # pytest inside the backend container (80% coverage gate)
make migrate                   # alembic upgrade head against the dev DB
make makemigration m='msg'     # alembic revision --autogenerate
make backend-shell             # sh inside the backend container
make seed-dev                  # idempotent dev admin user (dev@example.com / dev-admin-password)
make reset-test-db             # drop + recreate pulse_test (rarely needed — see below)
```

`make seed-dev` creates a verified admin user in the dev DB so you can sign in to `/admin/` immediately. Idempotent — running it twice is fine; override defaults via `DEV_ADMIN_EMAIL` / `DEV_ADMIN_PASSWORD` / `DEV_ADMIN_NAME`. Use this instead of hand-running SQL when you need to click through the UI.

`make reset-test-db` exists for the branch-switching edge case: if a feature branch added migration `0002` and you applied it to `pulse_test` (via `make test`), then switched back to `main` where that revision doesn't exist, the next `make test` fails with `Can't locate revision`. The `_migrate` fixture auto-recovers from this — drops + recreates the DB and retries once — but if you want to do it manually, this target is the same operation.

Service ports default to standard (5432/8000/4321) but the local `.env` remaps to `55432/58000/14321` because this dev machine has other Compose stacks on those ports. Override via `DB_HOST_PORT` / `BACKEND_HOST_PORT` / `FRONTEND_HOST_PORT` in `.env`.

There is no host-side `npm` or `python` install required for local development — everything lives in containers. **Production builds run on the VPS**: the Ansible playbook `git pull`s the repo at `/opt/pulse/source`, then runs `uv sync` (backend) and `npm ci && npm run build` (frontend) there. The shared VPS therefore has `nodejs` + `npm` installed via apt (`state: present` only, no third-party repos). This pattern matches the other Axiolo deploys (`image-compressor`, `sitechecker`, `octoping`).

## Architecture: Astro frontend → FastAPI → Postgres (RLS preserved)

Pulse used to be a static Astro site talking directly to Supabase. It now has a real backend. The shape:

- **`src/pages/index.astro` + `src/components/deck/`** — client-facing card deck (React island). **Auth is unchanged from the user's perspective**: a 16-hex-char token in `?t=` becomes the `X-Pulse-Token` header on every API call. The frontend has zero notion of database connections. As of migration `0015` that token identifies a per-**recipient** row, not the engagement (see "Multi-respondent engagements" below) — the deck UI is otherwise unchanged.
- **`src/pages/admin.astro` + `src/components/admin/`** — operator console (React island, HashRouter: `#/client/<id>`, `#/settings/<tab>`, `#/superadmin`). Email/password + Google OAuth + Microsoft 365 OAuth + signed-cookie sessions. Honors `?return_to=` (same-origin only, `src/lib/return-to.ts`) for the MCP consent bounce and shows OAuth `?error=` codes on the login card.
- **Frontend stack**: Astro (`output: "static"`) + React islands (`client:only="react"`) + Tailwind v4 + shadcn/ui; tokens in `src/styles/theme.css`. Other pages: `invite.astro`, `unsubscribe.astro`, `preview.astro` (admin deck preview), legal `privacy`/`terms`. The retired `/v2/*` URLs are redirect stubs (`src/components/LegacyRedirect.astro`) that forward to the canonical page keeping `?query#hash`; the old v1 vanilla-TS UI was removed.
- **`src/lib/api.ts`** — the only data-layer module. Exposes `clientApi` (token-authed) + `authApi` + `adminApi` (cookie-authed). Every island imports from here; **no module imports from anywhere else for HTTP**.
- **`api/`** — FastAPI app (Python 3.13, SQLModel ORM, asyncpg, Alembic). All endpoints under `/api/`.
- **Postgres** — the tenant model is `organizations` → `clients` (real customer companies) → `engagements` (the shared card deck) → `recipients` (per-respondent magic-link tokens). `cards` hang off the engagement; `responses` + `uploads` hang off the **recipient** (each respondent answers independently). Plus `users` / `organization_memberships` / `oauth_identities` etc. for the operator side. RLS scopes every tenant table.

The frontend and backend communicate over HTTP, but **RLS is still the multi-tenant backstop**: the FastAPI client middleware does `SET LOCAL pulse.token = $1` on a `pulse_anon` DB connection before every client-facing query. A bug in a route handler can't leak across tenants because the database refuses.

### The role-flip pattern (read this before writing tests)

Four Postgres roles:
- `pulse_owner` — schema owner; runs migrations; bypasses RLS by virtue of ownership.
- `pulse_anon` — no `BYPASSRLS`. `get_anon_session` in `api/pulse_api/db.py` connects as this role and sets the `pulse.token` + `pulse.org_id` GUCs per request. RLS policies fire on every client-facing query.
- `pulse_member` — no `BYPASSRLS`. `get_org_scoped_session` connects as this role with `pulse.org_id` set to the active org. Owns the `/api/admin/*` surface — a forgotten `where org_id = ...` in a handler can't leak across tenants because RLS refuses.
- `pulse_admin` — `BYPASSRLS`. Reserved for `/api/superadmin/*` (PR 5), the OAuth/invite resolution paths that must cross orgs, and migrations.

Tests can't easily use four separate connections (they wouldn't see each other's uncommitted seed data inside the rollback transaction). Instead, `tests/conftest.py` opens **one** connection as the owner role and flips it mid-transaction via `SET LOCAL ROLE pulse_anon` (or `pulse_member`) + `select set_config('pulse.token', ...)` / `set_config('pulse.org_id', ...)`. The override of `get_anon_session` in the `client` fixture does exactly this; tests that want to exercise RLS directly (`tests/test_rls_isolation.py`, `tests/test_multi_tenant_isolation.py`) call the `become_anon(conn, token=...)` / `become_member(conn, org_id=...)` helpers after seeding.

**Three gotchas the test pattern catches that you'll re-discover otherwise:**

1. **`SET LOCAL pulse.token = :t` does NOT accept bound params** — Postgres `SET` doesn't take `$1`. Use `select set_config('pulse.token', :t, true)`. Same bug nearly shipped to production; see `db.py` `get_anon_session`.
2. **`pytest-asyncio` defaults to a fresh event loop per test**, which breaks session-scoped SQLAlchemy engines (asyncpg callbacks bound to the wrong loop). Fixed via `asyncio_default_fixture_loop_scope = "session"` + `asyncio_default_test_loop_scope = "session"` in `pyproject.toml`.
3. **`coverage.py` doesn't follow into greenlet workers** — SQLAlchemy async runs ORM ops via `_greenlet_spawn`, so without `concurrency = ["thread", "greenlet"]` in `[tool.coverage.run]`, route + repo coverage gets under-reported by ~15%. Tests pass but the gate looks misleadingly low.

## Auth subsystems (two of them, share zero code)

- **Client** (the consultant's customer): magic URL `?t=<16-hex>`. Frontend sends it as `X-Pulse-Token`. Backend middleware sets `pulse.token` and `pulse.org_id` (resolved from the **recipient** row that owns the token) on a `pulse_anon` connection; RLS does the rest. `pulse_request_engagement_id()` resolves token→recipient→engagement, so the shared `cards` policies are unchanged while `responses`/`uploads` scope to the recipient.
- **User** (operator — Tom, future teammates): email+password OR Google OAuth OR Microsoft 365 OAuth, signed-cookie session via `itsdangerous`. Session payload is `{user_id, active_org_id}`. Middleware (`get_current_org_member`) loads the `(user, membership)` pair, then `get_org_scoped_session` opens a `pulse_member` connection with `pulse.org_id` set. The `pulse_member` role has no BYPASSRLS, so a forgotten `where org_id = ...` in a handler can't leak cross-tenant. `users.is_admin` is gone — admin powers come from `organization_memberships.role = 'owner'`, and the cross-org superadmin tier comes from `users.is_superadmin`.

`get_current_user` resolves cookie OR `Authorization: Bearer pulse_<key>`. Cookie wins if both are present, EXCEPT for org attribution: a Bearer call always uses the key's `org_id`, never the cookie's. The corresponding deps:

- `get_current_user` — User only, no org context.
- `get_current_org_member` — `(user, membership)` for the active org.
- `require_owner` — 403 if membership.role != owner. Mount on owner-gated routes.
- `get_current_superadmin` — 403 unless `is_superadmin`. Uses `pulse_admin` (BYPASSRLS) by definition.
- `get_org_scoped_session` — yields the `pulse_member` session every `/api/admin/*` route depends on.

Active-org priority order: API key `org_id` → session `active_org_id` → `users.last_active_org_id` → 403. Pre-PR-2 cookies (no `active_org_id`) keep working by backfilling from the user row; the next sign-in mints a fresh cookie with the right shape.

Token primitives all use `itsdangerous.URLSafeTimedSerializer` with per-purpose salts (`pulse-session`, `pulse-email-verify`, `pulse-password-reset`, `pulse-oauth-state-google`, `pulse-oauth-state-microsoft`). A token signed for one purpose can never redeem as another even with the same `SESSION_SECRET` — explicit tests lock this in (`tests/unit/test_tokens.py`).

OAuth state: cookie-based CSRF. The authorize endpoint generates a random state, signs it as a `oauth_state_{provider}` cookie, builds the provider URL with the same state. The callback verifies the cookie matches the URL state before doing any work. **Self-signup is disabled**: when an OAuth callback resolves to an unknown email, the route looks up a pending `organization_invites` row for that email and accepts it transactionally (creates user + membership, marks the invite accepted). With no pending invite, the callback redirects to `/admin/?error=invitation_required` and creates no user.

### Multi-respondent engagements (recipients, invites, reminders)

An engagement is a shared deck of `cards`; each **recipient** (`recipients` table, migration `0015`) is one respondent with its own 16-hex `token`, email, per-recipient `last_active_at`, and invite/reminder state. Multiple recipients share one engagement's cards but answer independently — `responses`/`uploads` carry a `recipient_id` (unique `(card_id, recipient_id)`), so the operator sees who answered what. Existing single-link engagements were backfilled to one legacy recipient carrying the old token, so old links + answers still work.

- **Manage recipients** on the engagement detail page: add (mints a token), remove (FK-cascades their answers), per-recipient copy-link. Routes: `GET/POST /api/admin/engagements/{id}/recipients`, `DELETE …/recipients/{rid}`, `POST …/invites`. MCP: `pulse_list_recipients` / `pulse_add_recipient`.
- **Invites** (explicit — nothing emails on its own): adding a respondent only mints their link. The operator copies the link or emails it via `POST /api/admin/engagements/{id}/invites` `{recipient_ids}` (send or resend; skips unsubscribed; 400 when the deck has no cards), backed by `_send_invites` in `admin_api.py`, which stamps `invited_at` on every send (so a resend restarts the reminder clock). Adding cards never emails anyone. MCP `pulse_add_recipient` takes an opt-in `send_invite=true`. `engagement_invite_email` in `auth/email_messages.py`.
- **Revising a deck in place**: `POST /api/admin/engagements/{id}/cards/bulk-delete` `{card_ids}` or `{all: true}` (ids off this engagement are ignored; answers + upload files go too; audit `card.bulk_delete`), and `import-markdown` with `replace: true` (MCP `pulse_import_deck(replace=true)`) deletes every card first in the same transaction, only once the Markdown parses. Both keep the engagement and its recipients, so respondent links don't change. UI: checkboxes + "Delete N" on the questions list, "Delete all questions" in the ⋯ menu, and an Add/Replace choice when importing into a non-empty deck.
- **Client contacts** (migration `0018`): `client_contacts` is a saved people list per client (email unique per client, case-insensitive; name/role optional; org-scoped RLS, no anon access). Adding a recipient upserts a contact on the engagement's client; `GET/POST /api/admin/clients/{id}/contacts` + `DELETE …/contacts/{cid}` manage it. The respondent picker (`src/components/admin/RespondentPicker.tsx`) type-aheads from it.
- **Reminders** (scheduled): the daily `pulse_api.jobs.send_reminders` job (cron `/etc/cron.d/pulse-reminders`, BYPASSRLS `admin_engine`) nudges invited-but-unfinished recipients. Gated by `settings.reminders_enabled` (env `REMINDERS_ENABLED`, **off by default**) + a per-engagement `engagements.reminders_enabled` pause; eligibility honors inactivity/cadence/max day thresholds (all env-configurable). `recipients_repo.list_due_reminders` is the WHERE-clause that decides who's due.
- **Unsubscribe**: every invite/reminder email carries a signed per-recipient unsubscribe link (own salt `pulse-reminder-unsubscribe`, helpers in `pulse_api/reminders.py`). Public `POST /api/reminders/unsubscribe` (rate-limited, BYPASSRLS) + `src/pages/unsubscribe.astro` flip `unsubscribed_at`.

### Page blocks (answers collected on a client document)

A client document (e.g. a QuickHost page) can collect answers instead of the deck. The page marks inputs with `<pulse-question id=…>` / `<pulse-grid id=…>` (rows/columns as `<pulse-row>` / `<pulse-col options="a|b">` children) and loads `public/embed/pulse-blocks.js` (served at `/embed/pulse-blocks.js`). Markup contract: `api/pulse_api/page_blocks.py` docstring.

- **Sync**: `POST /api/admin/engagements/{id}/page` `{html, page_url?}` (or upload the `.html` via the questions list's Import) parses the blocks server-side (no URL fetching) and upserts one card per block on `cards.block_id` (migration `0022`): rewording keeps answers, removed blocks are reported `missing` (not deleted), a type change 400s. Grid blocks are `response_type='grid'`, rows/columns in `cards.block_config`, answers `{"cells": {row: {col: value}}}`. Audit `engagement.page_sync`.
- **Respondent links**: `engagements.page_url` (Edit engagement → "Answer on a web page", or the sync body) makes invite/reminder/copy links `{page_url}?t=<token>` (`reminders.deck_url` / `clipboard.deckUrl`), and the deck redirects there.
- **Embed API** (`routes/embed.py`): `GET /api/embed/blocks`, `POST /api/embed/responses {block_id, value}` — token-authed like the deck, saves via `client_api.save_response` (alerts, webhooks, progress unchanged); an emptied answer goes back to `viewed`. `page_blocks.clean_answer` is the validation boundary.
- **Saves are changes**: a question sends its whole text; a grid sends only the cells that changed ("" clears one), merged server-side (`page_blocks.clean_change` / `apply_change`), so people editing different rows don't clobber each other.
- **Shared answers** (migration `0023`, `engagements.shared_answers`, Edit engagement toggle): everyone edits ONE answer per card and can overwrite each other. Current answers live in `shared_answers` (who/when), every save is appended to `answer_events` (actor + name snapshot that survives removal, and the change). The embed API resolves the token on the anon session, then reads/writes these on the BYPASSRLS admin engine filtered on that engagement id, with a per-card advisory lock around the merge; members get org-scoped RLS read. The page polls every 20s to pick up others' edits (never over a field being typed in). Admin shows the current answer, "Last changed by", and History per card; list progress counts shared answers; reset clears both tables. Completion alerts/webhooks don't fire in shared mode yet.
- **CORS**: `pulse_api/embed_cors.py` answers ONLY `/api/embed/*`, ONLY for `EMBED_ALLOWED_ORIGINS` (comma list, `https://*.quickhost.ing` wildcard), never with credentials.
- **Tests**: `tests/test_page_blocks.py`, `src/lib/grid.test.ts`.

### Deck templates (reusable decks)

An org saves an engagement's deck as a template and starts new engagements from it (migration `0024`). A template is a JSON snapshot, not an engagement: `deck_templates` (`cards` jsonb in deck order, `settings` jsonb, name unique per org case-insensitively; org-scoped RLS for `pulse_member`, no anon access). Templates were deliberately NOT modelled as flagged engagements, which would have needed a filter in the list, status rollups, reminders job and MCP listing.

- **Snapshot** (`POST /api/admin/templates` `{engagement_id, name, description?}`, or `PATCH …/templates/{id}` with `engagement_id` to save over one): operator-written shared cards only (`source='operator'`, no `recipient_id`, no `block_id`), so AI follow-ups and page-block cards never enter a template. No answers, respondents or brief. Settings kept: voice, reminders, reactive cards, transcription. `attachment_path` is copied as-is (attachment files are never deleted and aren't engagement-scoped). Audit `template.create` / `template.update` / `template.delete`.
- **Start from a template**: `POST /api/admin/engagements` takes an optional `template_id` and creates the engagement, its cards and settings in one transaction, stamping `engagements.template_id`. Reactive cards and transcription are applied only when the org/server allows them, otherwise left off without an error. Nobody is emailed and no recipient is created: the result is a draft the operator edits and previews on the engagement page. Edits never flow back to the template. There is no template editor; a template changes by saving an edited engagement over it.
- **Review banner**: an engagement with a `template_id`, cards, no invited respondent and no answers shows "Review this deck before you send it" (dismissal is per engagement in `localStorage`). A respondent's link works the moment they are added, which is why the banner says to finish editing first.
- **Reorder**: `POST /api/admin/engagements/{id}/cards/reorder` `{card_ids}` (every shared card exactly once) reassigns those cards' existing `order_index` values in the new order, so recipient-scoped AI cards keep theirs. Two-step update because the unique `(engagement, order_index)` constraint isn't deferrable. Audit `card.reorder`. UI: Move up / Move down in each question's ⋯ menu.
- **Importer**: `card_import.py` accepts an optional `**Pre-filled:**` block (aliases `Prefilled`, `Pre-filled value`, `Default`) on `confirm-edit` cards and stores it as `default_value`, which the deck shows as "What we have".
- **MCP**: `pulse_list_templates`, `pulse_get_template`, `pulse_save_template`, and `template_id` on `pulse_create_engagement`.
- **UI**: "Start from" picker with a question preview in the New engagement dialog, "Save as template" in the engagement ⋯ menu, and a Templates dialog (preview, rename, delete) from the engagement list header.
- **Tests**: `tests/test_deck_templates.py`; pure helpers in `src/lib/` have Vitest tests.

### Completion alerts (owner email when a respondent finishes)

When a respondent's last visible card (shared deck + their own AI follow-ups) gets an `answered`/`skipped` response, the engagement owner is emailed once ("Jane finished 2027 Revenue Plan", link to `/admin/#/client/{id}`). Owner = `engagements.created_by` while still a member of the org, else every org owner. Code: `api/pulse_api/completion.py`; template `respondent_finished_email`.

- **Trigger**: `save_response` runs the cheap `completion.alert_due` on the request session, then `schedule_completion_check` — the same detached-task pattern as reactive cards. A save that schedules a reactive generation skips this; `reactive.schedule_generation` runs the check after every generation instead. A respondent with any `pending` generation (younger than 10 min) is never due — follow-ups would make the alert premature, and the deck may have stopped waiting on an earlier card's generation.
- **Backfill**: migration `0020` stamps respondents who had already finished, so their first post-deploy edit doesn't send a late alert.
- **Once-only**: `recipients.completed_notified_at` (migration `0020`) is claimed by a conditional UPDATE that re-checks completeness; it re-alerts only if a card was added after it and the respondent finished that too. Always on — no setting yet.
- **Tests**: `tests/test_completion_alerts.py`. `conftest.py` stubs the scheduler by default so other tests that finish a deck don't spawn jobs against the real admin engine.

### Outbound webhook (Reba signals)

Per-org webhook so Reba (Axiolo's SDR agent, signal loop PR 4) learns what a respondent does with a deck. Pulse only sends. Code: `api/pulse_api/webhooks.py`; SPEC §16 has the full contract.

- **Settings**: `organizations.webhook_url` (https, check constraint) + `webhook_secret` (migration `0021`). Off unless both are set. Owner-only `PUT /api/orgs/me/webhook` `{url, secret?}` (omit the secret to keep it) / `DELETE` to clear; audit `org.webhook_update` (metadata: URLs + whether a secret is set, never the secret). `GET /api/orgs/me` returns `webhook_url` + `webhook_secret_set` only: `repos/orgs.py::_ORG_COLUMNS` reduces the secret to a boolean. UI: "Outbound webhook" section on Settings → Organization (owners).
- **Events**: `deck_opened` (first `GET /api/me`; `recipients.first_opened_at` is the once-ever claim, set even with no webhook; backfilled for anyone who'd already used their deck), `deck_answered` / `contact_shared` (`save_response`, state `answered` only), `deck_completed` (scheduled from `completion.run_completion_check` right after a successful claim, before and independent of the email). Ids: `opened:<rid>`, `answered:<response_id>:<epoch updated_at>`, `contact:<response_id>:<epoch updated_at>`, `completed:<rid>:<epoch claim>`.
- **Signing**: `X-Reba-Signature: t=<unix>,v1=<hex HMAC-SHA256(secret, "<t>.<raw body>")>`, re-signed on every attempt (receiver window is 3 minutes).
- **Delivery**: detached `asyncio` tasks with a strong-reference registry (never `BackgroundTasks`), BYPASSRLS `admin_engine` short sessions, no session open during HTTP. The answer job retries its read until the save's `updated_at` is visible (the row may already exist from a `viewed` save). httpx 5 s timeout, 4 attempts, backoff on network errors and 5xx; failures are logged, never raised.
- **Tests**: `tests/test_webhooks.py` (respx-mocked receiver; verifies body + signature). `conftest.py` stubs the three `schedule_*` functions by default.

### Reactive cards (LLM follow-ups on corrections)

When a respondent corrects a `confirm-edit` card (`{confirmed: false, correction}` saved as `answered` — the ONLY trigger; notes/free-text/skips never trigger, and AI cards never re-trigger), `api/pulse_api/reactive.py` may insert up to 2 **recipient-scoped** follow-up cards (`cards.recipient_id` set, `source='ai'`, `generated_from_response_id` back-link — migration `0017`) into that respondent's deck live. SPEC §15 is the product spec; the design plan is `~/.claude/plans/when-a-respondent-makes-virtual-pelican.md`.

- **Three gates, all default-off, re-read fresh per generation**: env (`ANTHROPIC_API_KEY` or `REACTIVE_FAKE_MODE`, + `REACTIVE_CARDS_ENABLED`) → `organizations.reactive_cards_allowed` (superadmin PATCH + toggle on `/admin/#superadmin`) → `engagements.reactive_cards_enabled` (edit-engagement dialog; 403 via `reactive.ensure_org_allowed` only on the false→true transition, shared with MCP `pulse_update_engagement`).
- **Scheduling — the load-bearing constraint**: `get_anon_session` holds the request's OUTER connection transaction until dependency teardown (the GUCs are `set_config(..., is_local=true)`), and background work runs BEFORE that teardown on this fastapi/starlette pairing. So `save_response` extracts the trigger text from the request body it already validated and calls `reactive.schedule_generation` — a detached `asyncio.create_task` with a strong-reference registry — never FastAPI `BackgroundTasks` (a task that waits for its own request's commit deadlocks: the commit waits for the task). The engine's context-load retry loop absorbs the few-ms commit-visibility window. **Apply the same pattern to any future post-request work in client routes.**
- **Engine phases** (all on the BYPASSRLS `admin_engine`; `pulse_anon`/`pulse_member` have SELECT-only on `card_generations`): gates + per-recipient cap (counts ATTEMPTS via `card_generations`, not created cards — cost bound) + the duplicate-follow-up guard (`cards_repo.has_unanswered_ai_followup` — an unanswered AI card already generated from THIS `response_id` skips a repeat generation outright; `responses` upserts on `(card_id, recipient_id)`, so re-editing the same card's correction reuses the same `response_id` and would otherwise dodge the dedup claim below) + dedup claim on unique `(response_id, trigger_hash)` committed BEFORE the LLM call → deck-listing read (session closed) → Anthropic call with NO session open (shared pool protection) → outcome write + `record_audit("card.reactive_generate", user_id=None)`. Failures mark the row `failed` and never surface to the respondent.
- **LLM call**: `anthropic` SDK (`AsyncAnthropic`), structured output via `output_config={"format": {"type": "json_schema", ...}}`, `stop_reason` checked before content (`refusal` → skipped). Respondent text is fenced (`<respondent_correction>`, embedded tags neutralized). `validate_proposals` is the REAL trust boundary: type whitelist (select/text only), length clamps, `attachment_path`/`default_value` forced None, `skip_allowed` forced True. Token usage + `cost_usd` (from `MODEL_PRICING`) recorded on every generation row — the superadmin usage report (`GET /api/superadmin/reactive-usage`, panel on both superadmin UIs) aggregates them per org.
- **Deck pickup** (`src/components/deck/`): a qualifying save does NOT advance — the deck stays on the corrected card in a "waiting" mode (inputs/actions not rendered) and polls `GET /api/generations?response_id=…` on a tight ~8s budget (`waitSchedule`). A completion inside that budget splices the new card(s) in after the corrected card and navigates straight into the first one; skipped/failed/budget-expiry all fall through to a normal `advance()`, and ONLY the budget-expiry path then falls back to a background poll on the original ~40s `pollSchedule` so a late completion still splices in behind the respondent. `src/lib/deck-order.ts` owns both schedules, `runPoll` (schedule is now a parameter), splice math, boot re-ordering that places AI cards after their parent, and the trigger check. User-driven navigation (nav-back/forward, picker jump) cancels an in-flight wait and is always honored.
- **Dev fake mode**: `REACTIVE_FAKE_MODE=true` = canned 2-card proposal, no key, zero outbound HTTP, every gate/cap/validation still exercised. Note `docker compose restart` does NOT re-read `.env` — use `docker compose up -d backend`.
- **Tests**: `tests/unit/test_reactive_unit.py` (pure functions), `tests/test_reactive_cards.py` (engine + routes, respx-mocked `api.anthropic.com`; await `reactive.wait_for_pending_generations()` after HTTP-driven saves), RLS isolation cases in `test_rls_isolation.py`. The commit-ordering behavior above is INVISIBLE to the suite (conftest replaces the session plumbing) — verify scheduling changes against the live stack.

### Voice transcription

Voice answers can be transcribed to text (`api/pulse_api/transcription.py`, migration `0019`). Two gates, both default-off: the deployment (`TRANSCRIPTION_ENABLED` + a known `TRANSCRIPTION_PROVIDER`; `transcription.available()`) and the per-engagement `engagements.transcription_enabled` opt-in (Edit engagement dialog; turning it on 400s when the server can't transcribe). It stays opt-in because it sends a respondent's recording to a third party — some clients (law firms) must never allow that.

- **Trigger**: the client upload route schedules `transcription.schedule_transcription(upload_id)` after a `kind='voice'` upload — the same detached `asyncio.create_task` pattern as reactive cards (never `BackgroundTasks`); the job retries the row load while the request's commit lands. Operators can (re)run it via `POST /api/admin/uploads/{id}/transcribe` (audit `upload.transcribe`).
- **Storage**: `uploads.transcript`, `transcript_status` (`pending`/`done`/`failed`), `transcript_provider`, `transcript_error`, `transcribed_at`. BYPASSRLS `admin_engine` writes on short sessions; the provider call runs with no session open.
- **Providers**: `_PROVIDERS` in `transcription.py` — only `fake` (dev: canned text, zero network) so far. A real provider (Deepgram planned) is one async function `(audio, mime) -> TranscriptResult` plus its key in settings.
- **UI**: transcript under the audio player on the engagement page (Transcribe / Retry actions; the detail query polls while anything is `pending`) and quoted in the Markdown export.
- **Tests**: `tests/test_transcription.py`; `conftest.py` forces transcription off by default so a developer's `.env` can't leak into other tests.

### Audit log + activity feed

Every mutating admin route writes a row to `audit_logs` via the small `record_audit(session, …)` helper in `api/pulse_api/audit.py`. The insert runs on the same session as the user action and commits atomically with it — a failed audit insert rolls the user action back too (correct behavior; don't try/except around it). Action names are a stable dotted enum (`client.create`, `member.invite`, `api_key.revoke`, etc.); the full set is the docstring of `audit.py` and the module-level `AUDIT_ACTIONS` frozenset. Tests assert both sides agree.

Read path is `GET /api/orgs/me/activity` — paginated, RLS-scoped, filterable by actor and action. The Activity tab on `/admin/#settings/activity` surfaces the feed inline; member-readable (no owner gate). Cross-org isolation is enforced by the same `pulse_member` + `pulse.org_id` policy as every other tenant table.

### API keys + MCP (non-browser callers)

Same operator identity, different credential. API keys are per-`(user, org)` Bearer tokens that let scripts and the MCP server reach the admin surface without holding a browser session.

- **Format**: `pulse_<32-hex>` (128 bits of entropy, `pulse_` prefix makes leaks greppable). On disk: SHA-256 of the raw key plus an indexed 8-char `prefix` column for cheap lookup. Constant-time hash compare. Argon2 is overkill — keys already have full entropy.
- **Scope**: each key is bound to an org (`api_keys.org_id`, NOT NULL post-0005). Bearer auth flips the request into a `pulse_member` session against the key's org — never the operator's session active org. This is what lets a developer hold one shell session against org A while running a script for org B via a key minted there.
- **Creation**: Settings page (`/admin/#settings`) → "API keys" section → Create. Defaults to the operator's active org; an `org_id` body field lets owners-of-multiple-orgs target a specific tenant (verified at create time). Raw key is shown **once** in the create modal; subsequent list views only show `pulse_<prefix>…`. Revoking sets `revoked_at` and stops the key immediately.
- **MCP endpoint**: served at both `/api/mcp` and `/api/mcp/` (the sub-app's single route is `/api/mcp/` via `streamable_http_app(streamable_http_path="/")`; `MCPEndpointMiddleware` in `mcp/endpoint.py` rewrites the bare path so there is no 307, and logs `mcp.bad_request` on 400s). Built on `mcp` 2.x (`MCPServer`, `mcp.server.mcpserver`); transport options (`stateless_http`, `json_response`, `transport_security`) are passed to `streamable_http_app()`, not the constructor. Streamable HTTP transport, stateless + JSON. Serves both the 2026-07-28 single-request protocol (no handshake; what Claude's connector opens with) and the legacy `initialize` handshake. Tools must raise `ToolError` (not `ValueError`) for errors the model should read: mcp 2 hides the message of any other exception behind "Error executing tool <name>". Accepts **either** an `Authorization: Bearer pulse_<key>` API key **or** an OAuth access token (see "OAuth 2.1" below). Auth is enforced at the HTTP layer by the SDK's `RequireAuthMiddleware` — the **whole endpoint, including `tools/list`, requires a valid token** (an unauthenticated request 401s with the OAuth discovery challenge; that's correct for the connector flow, and legacy key callers always send their credential). `authenticate_request(ctx)` reads the already-validated `AccessToken` from context (`get_access_token()`) and returns `(user, org_id)` from its claims, so each tool opens a member-scoped session against that org.

Client config (Claude Code / claude.ai), production:

```json
{
  "mcpServers": {
    "pulse": {
      "url": "https://pulsecheck.ing/api/mcp/",
      "headers": { "Authorization": "Bearer pulse_<key>" }
    }
  }
}
```

Local dev swaps the URL to `http://localhost:58000/api/mcp/`.

Design notes for the whole API-keys + MCP feature live at `~/.claude/plans/piped-noodling-cook.md` — read it before reopening anything load-bearing here.

#### OAuth 2.1 (Claude Desktop "custom connector")

Claude Desktop's connector flow speaks OAuth 2.1, not a static bearer key, so the MCP endpoint is **also** a first-party OAuth **authorization + resource server** (Anthropic `mcp` SDK's `OAuthAuthorizationServerProvider`). The two credential shapes — `pulse_<key>` and an OAuth access token — converge in one `PulseTokenVerifier` and both yield an `AccessToken` carrying `claims["org_id"]`, so the tool layer is unchanged.

- **Connect**: Claude Desktop → Settings → Connectors → Add custom connector → URL `https://pulsecheck.ing/api/mcp`. Leave OAuth Client ID/Secret blank — Claude self-registers via Dynamic Client Registration (RFC 7591).
- **Flow**: unauthenticated `/api/mcp/` → `401` + `WWW-Authenticate: … resource_metadata=…` → Claude fetches the PRM + AS metadata, registers (DCR), opens `/authorize` in the browser → Pulse **consent page** (reuses the `/admin` session — sign in if needed; multi-org operators pick the org) → Approve → auth code → `/token` (PKCE S256) → audience-bound access + refresh tokens → connected.
- **Endpoints live at the domain ROOT** (issuer = `frontend_base_url`, i.e. `https://pulsecheck.ing`), NOT under `/api/`: `/.well-known/oauth-authorization-server`, `/.well-known/oauth-protected-resource/api/mcp`, `/authorize`, `/authorize/consent`, `/token`, `/register`, `/revoke`. nginx proxies these to the backend via `^~`/`=` `location` blocks in Pulse's own site file (they outrank the `~ /\.` dotfile-deny so `.well-known` isn't blocked).
- **Legacy domain**: `pulse.axiolo.com` (the earlier domain) still serves `/api/` + the OAuth endpoints for existing connectors (grants bound to `https://pulse.axiolo.com/api/mcp`; `LEGACY_BASE_URLS` → `settings.mcp_accepted_resources`, and the MCP Host allowlist), serves `/embed/` directly, and 301-redirects every other request to `pulsecheck.ing`. Discovery is not per host (metadata and the 401 challenge always name `pulsecheck.ing`): Claude refreshes straight at its stored `/token` URL so existing connectors are fine, but a connector that re-runs discovery against the old URL must be re-added at the new one.
- **Token model**: opaque, SHA-256-hashed + 8-char prefix like API keys (instant revocation via `revoked_at`), bound to `(user, org, client)` and audience-bound to `mcp_resource_url`. Access 1h, refresh 30d (both rotated on refresh). Org membership is re-checked on every call — a removed member loses access immediately, not at token expiry.
- **Scope**: a single `mcp` scope grants the same admin tool surface an API key does, scoped to the chosen org. Tables `oauth_clients` / `oauth_authorization_codes` / `oauth_grants` (migration 0008, app-layer gated like `api_keys`, no RLS).
- Code: `api/pulse_api/mcp/oauth/` (`provider.py`, `verifier.py`, `tokens.py`, `routes.py`) + the RS wiring in `mcp/server.py`. Source-of-truth plan: `~/.claude/plans/bright-purring-nygaard.md`.

## Database

Schema in `api/migrations/versions/0001_initial_schema.py`. All raw SQL via `op.execute()` because Alembic autogen can't represent RLS / triggers / helper functions / column-scoped grants. SQLModel classes in `api/pulse_api/models/` are the canonical type sources for future autogen migrations.

The `db-init` directory contains `01-pulse-roles.sql` — runs once on a fresh DB volume to create the `pulse_anon` + `pulse_admin` roles + the `pulse_test` database. In production this is done by the Ansible `postgres-pulse` role from vaulted vars.

Adding a card response type means: (1) update the `response_type` CHECK constraint in a new Alembic migration, (2) extend the deck inputs in `src/components/deck/inputs.tsx` + `encode-response.ts`, (3) extend the admin display formatter in `src/components/admin/detail/parts.tsx` (and the card editor), (4) extend the export renderer in `src/lib/markdown-export.ts`. SPEC §4 has the canonical list + `response_value` shapes.

## File uploads

Local-disk under `settings.upload_dir` (`/var/lib/pulse/uploads/` in prod). Path convention `{client_id}/{card_id}/{uuid}-{filename}`. The trust boundary is the `client_id` prefix — `api/pulse_api/storage.py` reconstructs paths from authenticated state (`pulse_request_client_id()`), never from the request body.

`resolve_within_upload_dir()` is the traversal defense: refuses absolute paths, `..` traversal, empty strings, and anything that resolves outside the upload root. Every disk read/write goes through it.

Tests get an autouse `tmp_uploads_dir` fixture that monkeypatches `settings.upload_dir` to a per-test tempdir, so files never leak across tests or to the dev volume.

## Active References (HTML deliverables)

`public/deliverables/<slug>.html` are static deliverables that cards can link to via `cards.attachment_path`. The client renders them in a sandboxed iframe modal (`sandbox="allow-scripts"`, no same-origin). Drop the file, push, wire the path from the admin Edit form — no code change.

## Brand system

Design tokens in `src/styles/theme.css` (Tailwind v4 + shadcn semantic tokens). The default theme is neutral; per-org branding is applied at runtime by `src/lib/branding.ts:applyBranding()`, which writes `--primary`/`--ink`/`--font-sans` etc. on `:root`. `src/styles/legal.css` styles the legal pages only. The Axiolo design system reference lives at `~/projects/axiolo/axiolo-branding/axiolo-design-system.md`.

## Tests

Pytest only, inside the backend container. Run `make test` (or `docker compose exec backend uv run pytest`). The suite has 232 tests at ~92% coverage, with the gate enforced at 80% via `pyproject.toml`. Three layers:

- **Unit tests** in `api/tests/unit/` — pure functions: argon2 password hashing, signed-cookie sessions, token roundtrip + salt isolation, storage path validation. No DB.
- **Endpoint tests** in `api/tests/test_*.py` — `httpx.AsyncClient` with `ASGITransport(app)`, each test wrapped in a transaction that rolls back at teardown. Provider HTTP (OAuth) mocked via `respx`.
- **RLS isolation** in `tests/test_rls_isolation.py` — direct SQL via `become_anon()`, no FastAPI. Proves the database-layer backstop independent of the application layer.

Fixtures of note: `client_authed` (token-authed httpx client), `admin_authed` (admin-session-authed httpx client), `seed_client` / `other_seeded_client` / `seed_cards` / `seed_user` / `seed_admin_user` / `captured_emails` / `tmp_uploads_dir`.

## Deployment

Production runs on a **shared Debian VPS** (other apps coexist on the same host). Ansible playbook in `deploy/`; the standard entry point is `./deploy.sh` at the repo root — the same script shape used by the other Axiolo deploys (`sitechecker`, `octoping`). It reads the vault password from `deploy/vault_secret`, prompts for the VPS sudo password (or takes `BECOME_PASSWORD`), warns if the local branch differs from origin, and supports `--check` / `--branch` / `--tags` / `--limit` (`--help` for the full list). `make deploy-check` / `make deploy-apply` delegate to it. See `deploy/README.md` for the full runbook.

**Critical constraint, baked into every role:** Ansible only performs narrow shared-host setup: install missing apt packages with `state: present` (no upgrades, no third-party repositories — `nodejs` + `npm` come from Debian apt, not NodeSource), and start/enable Postgres + nginx. The other roles (`postgres-pulse`, `backend`, `frontend`, `nginx-site`, `tls`) are scoped to their own paths/units/DB/roles only. First-run command is always `./deploy.sh --check` (wraps `ansible-playbook … --check --diff`) so the operator can read every diff before applying.

If you're editing Ansible: anything outside prerequisite package installation/service start and Pulse's owned paths (`/opt/pulse/`, `/etc/pulse/`, `/var/www/pulse/`, `/var/lib/pulse/`, `/etc/nginx/sites-available/pulse`, `pulse-api.service`, `pulse_*` DB roles, the `pulse` database) is a bug — even if the playbook syntax-checks clean. Pre-existing other apps depend on the rest of the box being untouched.

The repo is cloned on the VPS via the operator's `~/.ssh/github_deploy_key` — the same SSH key already used by `image-compressor`, `sitechecker`, and `octoping`. It has access to all Axiolo-Marketing repos, so no per-repo Deploy Key is needed. The preflight role copies it to `/etc/pulse/deploy_key` (0600, pulse-owned), and the backend role's `ansible.builtin.git` task uses `key_file:` against that path.