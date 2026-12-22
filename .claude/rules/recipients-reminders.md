---
paths:
  - "api/pulse_api/reminders.py"
  - "api/pulse_api/jobs/**"
  - "api/pulse_api/routes/reminders.py"
  - "api/pulse_api/routes/admin_api.py"
  - "api/pulse_api/repos/recipients.py"
  - "api/pulse_api/repos/client_contacts.py"
  - "api/pulse_api/models/recipient.py"
  - "api/tests/test_reminders.py"
  - "src/components/admin/RespondentPicker.tsx"
  - "src/components/admin/EngagementDetail.tsx"
  - "src/components/unsubscribe/**"
---

# Multi-respondent engagements (recipients, invites, reminders)

An engagement is a shared deck of `cards`; each **recipient** (`recipients` table, migration `0015`) is one respondent with its own 16-hex `token`, email, per-recipient `last_active_at`, and invite/reminder state. Multiple recipients share one engagement's cards but answer independently — `responses`/`uploads` carry a `recipient_id` (unique `(card_id, recipient_id)`), so the operator sees who answered what. Existing single-link engagements were backfilled to one legacy recipient carrying the old token, so old links + answers still work.

- **Manage recipients** on the engagement detail page: add (mints a token), remove (FK-cascades their answers), per-recipient copy-link. Routes: `GET/POST /api/admin/engagements/{id}/recipients`, `DELETE …/recipients/{rid}`, `POST …/invites`. MCP: `pulse_list_recipients` / `pulse_add_recipient`.
- **Invites** (explicit — nothing emails on its own): adding a respondent only mints their link. The operator copies the link or emails it via `POST /api/admin/engagements/{id}/invites` `{recipient_ids}` (send or resend; skips unsubscribed; 400 when the deck has no cards), backed by `_send_invites` in `admin_api.py`, which stamps `invited_at` on every send (so a resend restarts the reminder clock). Adding cards never emails anyone. MCP `pulse_add_recipient` takes an opt-in `send_invite=true`. `engagement_invite_email` in `auth/email_messages.py`.
- **Revising a deck in place**: `POST /api/admin/engagements/{id}/cards/bulk-delete` `{card_ids}` or `{all: true}` (ids off this engagement are ignored; answers + upload files go too; audit `card.bulk_delete`), and `import-markdown` with `replace: true` (MCP `pulse_import_deck(replace=true)`) deletes every card first in the same transaction, only once the Markdown parses. Both keep the engagement and its recipients, so respondent links don't change. UI: checkboxes + "Delete N" on the questions list, "Delete all questions" in the ⋯ menu, and an Add/Replace choice when importing into a non-empty deck.
- **Client contacts** (migration `0018`): `client_contacts` is a saved people list per client (email unique per client, case-insensitive; name/role optional; org-scoped RLS, no anon access). Adding a recipient upserts a contact on the engagement's client; `GET/POST /api/admin/clients/{id}/contacts` + `DELETE …/contacts/{cid}` manage it. The respondent picker (`src/components/admin/RespondentPicker.tsx`) type-aheads from it.
- **Reminders** (scheduled): the daily `pulse_api.jobs.send_reminders` job (cron `/etc/cron.d/pulse-reminders`, BYPASSRLS `admin_engine`) nudges invited-but-unfinished recipients. Gated by `settings.reminders_enabled` (env `REMINDERS_ENABLED`, **off by default**) + a per-engagement `engagements.reminders_enabled` pause; eligibility honors inactivity/cadence/max day thresholds (all env-configurable). `recipients_repo.list_due_reminders` is the WHERE-clause that decides who's due.
- **Unsubscribe**: every invite/reminder email carries a signed per-recipient unsubscribe link (own salt `pulse-reminder-unsubscribe`, helpers in `pulse_api/reminders.py`). Public `POST /api/reminders/unsubscribe` (rate-limited, BYPASSRLS) + `src/pages/unsubscribe.astro` flip `unsubscribed_at`.
