---
paths:
  - "api/pulse_api/transcription.py"
  - "api/tests/test_transcription.py"
  - "src/components/deck/*[vV]oice*"
---

# Voice transcription

Voice answers can be transcribed to text (`api/pulse_api/transcription.py`, migration `0019`). Two gates, both default-off: the deployment (`TRANSCRIPTION_ENABLED` + a known `TRANSCRIPTION_PROVIDER`; `transcription.available()`) and the per-engagement `engagements.transcription_enabled` opt-in (Edit engagement dialog; turning it on 400s when the server can't transcribe). It stays opt-in because it sends a respondent's recording to a third party — some clients (law firms) must never allow that.

- **Trigger**: the client upload route schedules `transcription.schedule_transcription(upload_id)` after a `kind='voice'` upload — the same detached `asyncio.create_task` pattern as reactive cards (never `BackgroundTasks`); the job retries the row load while the request's commit lands. Operators can (re)run it via `POST /api/admin/uploads/{id}/transcribe` (audit `upload.transcribe`).
- **Storage**: `uploads.transcript`, `transcript_status` (`pending`/`done`/`failed`), `transcript_provider`, `transcript_error`, `transcribed_at`. BYPASSRLS `admin_engine` writes on short sessions; the provider call runs with no session open.
- **Providers**: `_PROVIDERS` in `transcription.py` — only `fake` (dev: canned text, zero network) so far. A real provider (Deepgram planned) is one async function `(audio, mime) -> TranscriptResult` plus its key in settings.
- **UI**: transcript under the audio player on the engagement page (Transcribe / Retry actions; the detail query polls while anything is `pending`) and quoted in the Markdown export.
- **Tests**: `tests/test_transcription.py`; `conftest.py` forces transcription off by default so a developer's `.env` can't leak into other tests.
