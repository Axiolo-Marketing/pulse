---
paths:
  - "api/pulse_api/page_blocks.py"
  - "api/pulse_api/embed_cors.py"
  - "api/pulse_api/routes/embed.py"
  - "api/pulse_api/repos/shared_answers.py"
  - "api/tests/test_page_blocks.py"
  - "public/embed/**"
  - "src/lib/grid*.ts"
  - "src/lib/shared-answers*.ts"
---

# Page blocks (answers collected on a client document)

A client document (e.g. a QuickHost page) can collect answers instead of the deck. The page marks inputs with `<pulse-question id=…>` / `<pulse-grid id=…>` (rows/columns as `<pulse-row>` / `<pulse-col options="a|b">` children) and loads `public/embed/pulse-blocks.js` (served at `/embed/pulse-blocks.js`). Markup contract: `api/pulse_api/page_blocks.py` docstring.

- **Sync**: `POST /api/admin/engagements/{id}/page` `{html, page_url?}` (or upload the `.html` via the questions list's Import) parses the blocks server-side (no URL fetching) and upserts one card per block on `cards.block_id` (migration `0022`): rewording keeps answers, removed blocks are reported `missing` (not deleted), a type change 400s. Grid blocks are `response_type='grid'`, rows/columns in `cards.block_config`, answers `{"cells": {row: {col: value}}}`. Audit `engagement.page_sync`.
- **Respondent links**: `engagements.page_url` (Edit engagement → "Answer on a web page", or the sync body) makes invite/reminder/copy links `{page_url}?t=<token>` (`reminders.deck_url` / `clipboard.deckUrl`), and the deck redirects there.
- **Embed API** (`routes/embed.py`): `GET /api/embed/blocks`, `POST /api/embed/responses {block_id, value}` — token-authed like the deck, saves via `client_api.save_response` (alerts, webhooks, progress unchanged); an emptied answer goes back to `viewed`. `page_blocks.clean_answer` is the validation boundary.
- **Saves are changes**: a question sends its whole text; a grid sends only the cells that changed ("" clears one), merged server-side (`page_blocks.clean_change` / `apply_change`), so people editing different rows don't clobber each other.
- **Shared answers** (migration `0023`, `engagements.shared_answers`, Edit engagement toggle): everyone edits ONE answer per card and can overwrite each other. Current answers live in `shared_answers` (who/when), every save is appended to `answer_events` (actor + name snapshot that survives removal, and the change). The embed API resolves the token on the anon session, then reads/writes these on the BYPASSRLS admin engine filtered on that engagement id, with a per-card advisory lock around the merge; members get org-scoped RLS read. The page polls every 20s to pick up others' edits (never over a field being typed in). Admin shows the current answer, "Last changed by", and History per card; list progress counts shared answers; reset clears both tables. Completion alerts/webhooks don't fire in shared mode yet.
- **CORS**: `pulse_api/embed_cors.py` answers ONLY `/api/embed/*`, ONLY for `EMBED_ALLOWED_ORIGINS` (comma list, `https://*.quickhost.ing` wildcard), never with credentials.
- **Tests**: `tests/test_page_blocks.py`, `src/lib/grid.test.ts`.
