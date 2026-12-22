---
paths:
  - "api/pulse_api/auth/**"
  - "api/pulse_api/db.py"
  - "api/pulse_api/routes/{auth,oauth,invites,orgs,superadmin}.py"
  - "api/tests/test_{auth,oauth,invite,require_owner}*.py"
  - "src/components/admin/auth/**"
  - "src/components/auth/**"
  - "src/components/invite/**"
  - "src/lib/providers.ts"
---

# Auth subsystems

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

## Google sign-in button

`src/components/auth/GoogleSignInButton.tsx` follows Google's branding guidelines (size, colors, font, logo). Don't restyle it to match the app.
