---
paths:
  - "api/migrations/**"
  - "api/pulse_api/models/**"
  - "api/pulse_api/repos/**"
  - "api/db-init/**"
---

# Database and migrations

The base schema is `api/migrations/versions/0001_initial_schema.py`; later migrations build on it. Every migration is handwritten raw SQL via `op.execute()` because Alembic autogen can't represent RLS / triggers / helper functions / column-scoped grants. `make makemigration m='msg'` runs `--autogenerate`, so use it only to get a numbered stub and replace the body with raw SQL. Keep the SQLModel classes in `api/pulse_api/models/` in step with the schema.

A new tenant table needs its RLS policies, its grants to `pulse_member` (and to `pulse_anon` only if respondents need it), and a cross-org isolation test. Migrations run as `pulse_owner`.

`api/db-init/01-pulse-roles.sql` runs once on a fresh DB volume to create the `pulse_anon` + `pulse_admin` roles + the `pulse_test` database. In production this is done by the Ansible `postgres-pulse` role from vaulted vars.

## Adding a card response type

1. The `response_type` CHECK constraint, in a new migration.
2. The API's type lists: `routes/admin_api.py`, `card_import.py` and `mcp/tools.py` (the list and the tool description).
3. The frontend type union and labels: `src/lib/api.ts` and `src/lib/response-types.ts`.
4. The deck: `CardView.tsx`, `inputs.tsx` and `encode-response.ts` in `src/components/deck/`.
5. The admin: `parts.tsx` and `CardEditorDialog.tsx` in `src/components/admin/detail/`.
6. The export renderer in `src/lib/markdown-export.ts`.
7. SPEC §4 (types + `response_value` shapes) and the `pulse-qa` skill, if operators can author the type.

`grid` is the exception: it is only created by page-block sync (see `page-blocks.md`), so it isn't in the authoring lists or the SPEC §4 table.
