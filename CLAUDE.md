# CLAUDE.md

Pulse is a mobile-first decision/validation tool. A consultant sends a client one secure URL. The client taps through a deck of pre-populated decision cards on their phone, confirms, corrects or uploads, and progress saves continuously. The operator manages engagements in `/admin/` and copies the answers out as Markdown.

`SPEC.md` is the product spec (data model, response types, Markdown export, operator runbook). Where it disagrees with the code on visuals, `src/styles/` wins.

## How we work

- **Who codes:** do small and medium changes directly. Use sub-agents for big features, and a fresh reviewer agent for risky changes (migrations, auth, RLS, deploy).
- **Testing:** test what you changed, once. Don't re-run passing tests or run the full suite by hand: the pre-push hook runs everything. Check as much as you need to for migrations, auth, RLS, deploys and bugs that are hard to reproduce.
- **Problems you notice along the way:** fix small, low-risk ones and say what you fixed. List bigger ones at the end and leave them alone.
- **Shipping:** once a change is verified, commit it to `main` locally, then ask before pushing and before deploying.
- **UI work:** check it in the browser at phone and desktop widths, do one pass to fix what looks wrong, then show it.
- **Updates:** say the plan in a sentence or two before starting. While working, give a short note when you start a major part, change the plan or launch something slow.
- **Other agents:** think independently. Verify what a sub-agent or reviewer says before acting on it, and don't stop just because one objects.
- **Design notes:** put anything worth keeping in this repo. Files in `~/.claude/plans/` are deleted automatically, so never link to them.

## Rules that always apply

- **Tenant isolation comes from Postgres RLS, not handler code.** Client routes use `get_anon_session`; `/api/admin/*` routes use `get_org_scoped_session`. Code on the BYPASSRLS `admin_engine` must filter by org or engagement itself.
- **Every mutating admin route calls `record_audit(session, …)`** on the same session, before the commit, with no try/except around it. New action names go in both the docstring and `AUDIT_ACTIONS` in `api/pulse_api/audit.py`.
- **Background work started from a client route uses the detached `asyncio.create_task` pattern** in `reactive.schedule_generation`, never FastAPI `BackgroundTasks`: those run before the request's transaction commits and deadlock. The test suite can't catch this, so verify against the live dev stack.
- **Secrets stored in the database are encrypted** in a column with an `_enc` suffix, and API responses only say whether one is set. One-way hashes are fine as they are. There is no encryption helper yet, and `organizations.webhook_secret` is a known plain-text exception waiting to be fixed; don't copy it.
- **Frontend HTTP belongs in `src/lib/api.ts`** (`clientApi`, `authApi`, `adminApi`). `providers.ts` and `UnsubscribeApp.tsx` are the only exceptions.
- **UI uses shadcn/ui defaults**: no native `<select>` or `<datalist>`, and no `window.alert/confirm/prompt`. Show errors inline next to what triggered them; use `toast()` for brief confirmations and a dialog for destructive ones.
- **The production server is shared with other apps.** Deploy code may only touch Pulse's own paths, units, roles and database. Always run `./deploy.sh --check` and read the diff first.

## Commands

Everything runs in Docker Compose. The dev stack must be up (`make dev`) for the rest.

```bash
make dev / make down           # start / stop the stack
make seed-dev                  # verified admin: dev@example.com / dev-admin-password
make seed-deck                 # demo deck with every operator-authored response type; prints its URL
make migrate                   # alembic upgrade head on the dev DB
make makemigration m='msg'     # new migration stub (write the body as raw SQL)
make backend-shell

make test                      # full pytest suite, 80% coverage gate
make back-lint                 # ruff
make front-test                # Vitest
make front-check               # oxlint + Vitest + typecheck + build
make test-e2e                  # Playwright; runs on the host, not in a container
make install-hooks             # once per clone: enables the pre-push hook
```

- **One backend test file:** `docker compose exec -T backend uv run pytest --no-cov tests/test_x.py`
- **One frontend test file:** `docker compose exec -T frontend npx vitest run src/lib/x.test.ts`
- **The pre-push hook** (`.githooks/pre-push`) runs `front-check`, `back-lint` and `test`. There is no CI. Playwright isn't part of the hook.
- **Ports:** `.env` remaps Postgres / backend / frontend to 55432 / 58000 / 14321 on this machine.
- **`.env` changes** need `docker compose up -d backend`; `restart` doesn't re-read the file.
- **`Can't locate revision`** after switching branches: the test fixtures recover on their own, or run `make reset-test-db`.

## Architecture

Astro static frontend with React islands → FastAPI → Postgres with RLS.

- **Deck** (`src/pages/index.astro`, `src/components/deck/`): what respondents see. The 16-hex token in `?t=` is sent as `X-Pulse-Token` and identifies one **recipient**, not the engagement.
- **Admin** (`src/pages/admin.astro`, `src/components/admin/`): operator console on a HashRouter (`#/client/<id>`, `#/settings/<tab>`, `#/superadmin`). Honors a same-origin `?return_to=` for the MCP consent page.
- **Other pages:** `invite`, `unsubscribe`, `preview` (admin deck preview), `privacy`, `terms`. `/v2/*` URLs are redirect stubs.
- **Frontend stack:** Astro (`output: "static"`), React islands (`client:only="react"`), Tailwind v4, shadcn/ui. Tokens are in `src/styles/theme.css`; `src/lib/branding.ts` applies each org's branding at runtime by setting CSS variables on `:root`. `legal.css` is only for the legal pages.
- **API** (`api/`): Python 3.13, FastAPI, SQLModel, asyncpg, Alembic. Endpoints are under `/api/`, except the MCP OAuth endpoints, which are at the domain root.
- **Data model:** `organizations` → `clients` (customer companies) → `engagements` (the shared deck) → `recipients` (one respondent each, with their own token). `cards` belong to the engagement; `responses` and `uploads` belong to the recipient.

### Postgres roles

- `pulse_owner`: owns the schema, runs migrations, bypasses RLS by ownership.
- `pulse_anon`: respondents. `get_anon_session` sets `pulse.token` and `pulse.org_id` per request.
- `pulse_member`: operators. `get_org_scoped_session` sets `pulse.org_id` to the active org.
- `pulse_admin`: BYPASSRLS. For superadmin, sign-in, invite and OAuth lookups that cross orgs, background jobs (reactive cards, transcription, completion alerts, webhooks, reminders) and shared answers in the embed API.

### Auth in brief

- **Respondents:** the token in the URL, nothing else.
- **Operators:** email + password, Google or Microsoft sign-in, with a signed session cookie; or `Authorization: Bearer pulse_<key>` for scripts and MCP. A Bearer call always uses the key's org. Self-signup is off: an unknown email needs a pending invite.

## Detailed rules by area

These files in `.claude/rules/` load on their own when you open matching code. Read the one you need yourself when planning, or when you edit through the shell.

| File | Covers |
|---|---|
| `auth.md` | Sessions, dependencies, org resolution, OAuth state, invites |
| `backend-tests.md` | Role-flip test pattern, fixtures, known traps |
| `completion-webhooks.md` | "Respondent finished" emails, outbound webhook to Reba |
| `database.md` | Migrations, new tenant tables, adding a response type |
| `deck-templates.md` | Templates, card reorder, Markdown importer |
| `deploy.md` | Ansible, `deploy.sh`, what Pulse owns on the server |
| `mcp.md` | API keys, MCP endpoint, OAuth server for Claude, legacy domain |
| `page-blocks.md` | `<pulse-question>` / `<pulse-grid>`, embed API, shared answers |
| `reactive-cards.md` | LLM follow-up cards, gates, scheduling, deck pickup |
| `recipients-reminders.md` | Recipients, invites, reminders, contacts, revising a deck |
| `transcription.md` | Voice transcription gates and providers |
| `uploads.md` | Upload paths, traversal defense, HTML deliverables |

The activity feed (`GET /api/orgs/me/activity`, Settings → Activity) reads the audit log and is open to every org member.
