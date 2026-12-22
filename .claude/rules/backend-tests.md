---
paths:
  - "api/tests/**"
  - "api/pyproject.toml"
  - "api/pulse_api/db.py"
---

# Backend tests: the role-flip pattern

The four Postgres roles are described in the root `CLAUDE.md`.

Tests can't easily use four separate connections (they wouldn't see each other's uncommitted seed data inside the rollback transaction). Instead, `tests/conftest.py` opens **one** connection as the owner role and flips it mid-transaction via `SET LOCAL ROLE pulse_anon` (or `pulse_member`) + `select set_config('pulse.token', ...)` / `set_config('pulse.org_id', ...)`. The override of `get_anon_session` in the `client` fixture does exactly this; tests that want to exercise RLS directly (`tests/test_rls_isolation.py`, `tests/test_multi_tenant_isolation.py`) call the `become_anon(conn, token=...)` / `become_member(conn, org_id=...)` helpers after seeding.

**Three gotchas the test pattern catches that you'll re-discover otherwise:**

1. **`SET LOCAL pulse.token = :t` does NOT accept bound params** — Postgres `SET` doesn't take `$1`. Use `select set_config('pulse.token', :t, true)`. Same bug nearly shipped to production; see `db.py` `get_anon_session`.
2. **`pytest-asyncio` defaults to a fresh event loop per test**, which breaks session-scoped SQLAlchemy engines (asyncpg callbacks bound to the wrong loop). Fixed via `asyncio_default_fixture_loop_scope = "session"` + `asyncio_default_test_loop_scope = "session"` in `pyproject.toml`.
3. **`coverage.py` doesn't follow into greenlet workers** — SQLAlchemy async runs ORM ops via `_greenlet_spawn`, so without `concurrency = ["thread", "greenlet"]` in `[tool.coverage.run]`, route + repo coverage gets under-reported by ~15%. Tests pass but the gate looks misleadingly low.

## Layers

- **Unit tests** in `api/tests/unit/` — pure functions: argon2 password hashing, signed-cookie sessions, token roundtrip + salt isolation, storage path validation. No DB.
- **Endpoint tests** in `api/tests/test_*.py` — `httpx.AsyncClient` with `ASGITransport(app)`, each test wrapped in a transaction that rolls back at teardown. Provider HTTP (OAuth) mocked via `respx`.
- **RLS isolation** in `tests/test_rls_isolation.py` — direct SQL via `become_anon()`, no FastAPI. Proves the database-layer backstop independent of the application layer.

Fixtures of note: `client_authed` (token-authed httpx client), `admin_authed` (admin-session-authed httpx client), `seed_client` / `other_seeded_client` / `seed_cards` / `seed_user` / `seed_admin_user` / `captured_emails` / `tmp_uploads_dir`.
