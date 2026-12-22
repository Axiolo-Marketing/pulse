---
paths:
  - "api/pulse_api/storage.py"
  - "api/pulse_api/routes/{uploads,attachments}.py"
  - "api/tests/test_{uploads,attachments}.py"
  - "api/tests/unit/test_storage.py"
  - "public/deliverables/**"
  - "src/components/deck/FileUpload.tsx"
---

# File uploads and deliverables

Local-disk under `settings.upload_dir` (`/var/lib/pulse/uploads/` in prod). Path convention `{engagement_id}/{recipient_id}/{card_id}/{uuid}-{filename}`. The trust boundary is the `{engagement_id}/{recipient_id}` prefix: `storage.build_storage_path()` builds it from ids resolved from the authenticated request, never from the request body.

`resolve_within_upload_dir()` is the traversal defense: refuses absolute paths, `..` traversal, empty strings, and anything that resolves outside the upload root. Every disk read/write goes through it.

Tests get an autouse `tmp_uploads_dir` fixture that monkeypatches `settings.upload_dir` to a per-test tempdir, so files never leak across tests or to the dev volume.

## Active References (HTML deliverables)

`public/deliverables/<slug>.html` are static deliverables that cards can link to via `cards.attachment_path`. The client renders them in a sandboxed iframe modal (`sandbox="allow-scripts"`, no same-origin). Drop the file, push, wire the path from the admin Edit form — no code change.
