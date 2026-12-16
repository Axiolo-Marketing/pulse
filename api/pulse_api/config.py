from pathlib import Path

from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]

# Values the Messages API accepts for ``output_config.effort``; "" omits it.
REACTIVE_EFFORT_LEVELS = frozenset({"", "low", "medium", "high", "xhigh", "max"})


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=PROJECT_ROOT / ".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    database_url: str
    anon_database_url: str | None = None
    admin_database_url: str | None = None
    member_database_url: str | None = None

    test_database_url: str | None = None
    test_anon_database_url: str | None = None
    test_admin_database_url: str | None = None
    test_member_database_url: str | None = None

    # ── Multi-tenant ─────────────────────────────────────────────────────
    # Whitespace/comma-separated list of operator emails granted
    # `is_superadmin = true`. Consumed by the 0004 data migration and by
    # `make seed-dev`. Empty means no superadmins (acceptable in dev).
    superadmin_emails: str = ""

    # Pulse is invite-only — `POST /api/auth/signup` returns 404 unless
    # this is explicitly enabled. Tests covering the email/password flow
    # override it. Never set true in production.
    signup_enabled: bool = False

    session_secret: str = ""
    session_cookie_name: str = "pulse_session"
    session_max_age_seconds: int = 60 * 60 * 24 * 30

    verify_email_token_max_age_seconds: int = 60 * 60 * 24 * 7        # 7 days
    reset_password_token_max_age_seconds: int = 60 * 60               # 1 hour
    invite_token_max_age_seconds: int = 60 * 60 * 24 * 7              # 7 days

    # Per-org logo uploads (Settings → Organization → Logo).
    max_org_logo_bytes: int = 500_000
    allowed_logo_mime_types: tuple[str, ...] = (
        "image/png",
        "image/jpeg",
        "image/svg+xml",
        "image/webp",
    )

    password_argon2_time_cost: int = 3
    password_argon2_memory_kb: int = 65536

    # Where the user-facing frontend lives. Used to build verification +
    # reset links that go into outbound emails.
    frontend_base_url: str = "http://localhost:14321"

    # ── MCP OAuth 2.1 authorization server ───────────────────────────────
    # Issuer base URL for the OAuth authorization server mounted at the
    # domain root (discovery metadata, /authorize, /token, /register,
    # /revoke). Empty → fall back to ``frontend_base_url``. In prod both
    # resolve to ``https://pulsecheck.ing``. The resource identifier
    # (audience) of issued access tokens is the MCP endpoint URL derived
    # from this via ``mcp_resource_url``.
    mcp_issuer_url: str = ""

    # Earlier public origins of this deployment (e.g.
    # ``https://pulse.axiolo.com`` after the move to ``pulsecheck.ing``),
    # separated by commas and/or whitespace. Connectors authorized there
    # hold grants bound to ``<legacy>/api/mcp`` and keep calling that host,
    # so those audiences stay accepted (see ``mcp_accepted_resources``) and
    # MCP's Host allowlist includes the legacy hosts.
    legacy_base_urls: str = ""

    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""

    microsoft_client_id: str = ""
    microsoft_client_secret: str = ""
    microsoft_tenant_id: str = "common"
    microsoft_redirect_uri: str = ""

    # Whitespace/comma-separated allowlist of trusted Microsoft Entra ID
    # tenant ids (the `tid` claim). `microsoft_tenant_id` above is left at
    # "common" so any work/school *or personal* Microsoft account can sign
    # in — but Microsoft doesn't send a reliable `email_verified` claim,
    # so a personal account's `email` claim can be attacker-set (the
    # "nOAuth" invite-hijack shape: register a Microsoft personal account
    # with someone else's email, then ride the OAuth callback's
    # email-lookup paths into their org). The callback's email-based
    # paths (existing-user-by-email match, implicit pending-invite
    # accept — see `routes/oauth.py`) only trust a Microsoft account's
    # email when its `tid` is on this list. Empty (the default) means no
    # tenant is pinned, so those paths are rejected for every Microsoft
    # account; the explicit invite-token-in-state path (signed token from
    # an emailed invite link) is unaffected and still works regardless.
    microsoft_allowed_tenant_ids: str = ""

    # ── Outbound email (Resend) ──────────────────────────────────────────
    # Transactional mail (org invites, email verification, password reset)
    # is sent via Resend's HTTPS API. Empty `resend_api_key` keeps
    # `send_email` in log-only mode — the default for dev + tests, where no
    # real mail should leave the box. `email_from` must be an address on a
    # Resend-verified domain, e.g. `Pulse <noreply@pulsecheck.ing>`.
    resend_api_key: str = ""
    email_from: str = ""

    # ── Scheduled reminders ──────────────────────────────────────────────
    # The daily reminder job (``python -m pulse_api.jobs.send_reminders``,
    # driven by cron) nudges recipients who were invited but haven't finished.
    # ``reminders_enabled`` is the deployment-wide master switch — OFF by
    # default so no reminders go out until an operator turns it on; the
    # per-engagement ``reminders_enabled`` column is a secondary pause. A
    # recipient becomes eligible once their engagement has been inactive for
    # ``reminder_inactivity_days``, then at most every ``reminder_cadence_days``,
    # capped at ``reminder_max`` total.
    reminders_enabled: bool = False
    reminder_inactivity_days: int = 7
    reminder_cadence_days: int = 7
    reminder_max: int = 3

    # ── Reactive cards (LLM-generated follow-up questions) ───────────────
    # When a respondent corrects a `confirm-edit` card, the generation
    # engine (`reactive.py`) evaluates the correction against the
    # engagement and may insert 1-2 follow-up cards into that respondent's
    # deck live. Three gates, all default-off: this deployment-wide switch
    # (plus a non-empty `anthropic_api_key`), the per-org
    # `organizations.reactive_cards_allowed` flag (superadmin-managed), and
    # the per-engagement `engagements.reactive_cards_enabled` flag (org
    # members). An empty `anthropic_api_key` disables the feature
    # regardless of `reactive_cards_enabled` — UNLESS `reactive_fake_mode`
    # is on, which waives the key requirement so the deck -> generation ->
    # poll -> splice loop is clickable locally with no key. Never set
    # `reactive_fake_mode` true in production.
    anthropic_api_key: str = ""
    reactive_cards_enabled: bool = False
    reactive_model: str = "claude-sonnet-5"
    # low | medium | high | xhigh | max; empty = omit (API default). Never
    # sent to Haiku models, which reject it (see reactive._output_config).
    reactive_effort: str = "low"
    # Headroom for any brief reasoning on models that think by default.
    reactive_max_output_tokens: int = 4096
    reactive_timeout_seconds: float = 60.0
    reactive_max_cards_per_generation: int = 2
    reactive_max_generated_per_recipient: int = 10
    reactive_max_trigger_chars: int = 4000
    reactive_fake_mode: bool = False

    # Voice transcription (``pulse_api/transcription.py``). Two gates, both
    # default-off: this deployment switch + a configured provider, and the
    # per-engagement ``engagements.transcription_enabled`` opt-in. Providers:
    # ``fake`` (dev only — canned text, no network, never in production).
    # Real providers (e.g. Deepgram) plug in behind the same interface.
    transcription_enabled: bool = False
    transcription_provider: str = "fake"
    # SDK-level retry count for transient errors (429/5xx/connection).
    # 2 matches the `anthropic` package's own default — set explicitly
    # (rather than relying on the SDK default) so tests can dial it to 0
    # for deterministic, fast error-path tests without real backoff
    # sleeps; production keeps automatic retries for transient failures.
    reactive_max_retries: int = 2

    cors_allowed_origin: str = "http://localhost:4321"
    # Origins whose pages may call the embed API (/api/embed/*) with a
    # respondent token — comma-separated; "https://*.quickhost.ing" allows
    # any subdomain. Empty = same-origin only.
    embed_allowed_origins: str = ""

    @property
    def embed_origins(self) -> list[str]:
        return [o.strip().rstrip("/") for o in self.embed_allowed_origins.split(",") if o.strip()]

    upload_dir: Path = Path("/var/lib/pulse/uploads")
    max_upload_bytes: int = 26_214_400
    # Per-recipient quota, checked in addition to the per-file cap above.
    # A valid token holder otherwise has no ceiling on total disk usage —
    # they could write files one-at-a-time forever. Both caps are
    # generous defaults for a card deck's worth of attachments/voice
    # notes; tune via env if a real engagement needs more.
    max_uploads_per_recipient: int = 100
    max_upload_bytes_per_recipient: int = 200_000_000

    # ── Observability ────────────────────────────────────────────────────
    sentry_dsn: str = ""
    environment: str = "development"
    log_level: str = "INFO"

    # ── Rate limits (per-IP, per-minute) ─────────────────────────────────
    rate_limit_default: str = "60/minute"
    rate_limit_token_validation: str = "10/minute"  # /api/me + /api/auth/login
    # Page blocks (/api/embed/*). A shared-answers page re-reads its blocks
    # every 20s per open tab and saves on every edit, and colleagues in one
    # office share an address, so this needs far more room than the token
    # validation limit: 240/minute is about 80 open tabs behind one IP.
    rate_limit_embed: str = "240/minute"
    rate_limit_account_enumeration: str = "5/minute"  # signup + forgot-password
    rate_limit_upload: str = "20/minute"  # client + admin file uploads
    rate_limit_sensitive: str = "10/minute"  # invite-accept, reset-password, verify-email

    @property
    def mcp_issuer_base(self) -> str:
        """Resolved OAuth issuer base URL (no trailing slash).

        Prefers ``mcp_issuer_url`` when set; otherwise falls back to
        ``frontend_base_url``. The MCP authorization server lives at the
        domain root, so this is the same origin Pulse already serves the
        frontend from.

        Returns:
            The issuer base URL with any trailing slash removed.
        """
        base = self.mcp_issuer_url or self.frontend_base_url
        return base.rstrip("/")

    @property
    def legacy_bases(self) -> list[str]:
        """Normalized ``legacy_base_urls``: split, stripped, no trailing ``/``.

        Returns:
            Legacy origins in the order given; empty entries dropped.
        """
        parts = self.legacy_base_urls.replace(",", " ").split()
        return [p.rstrip("/") for p in parts if p.rstrip("/")]

    @property
    def mcp_accepted_resources(self) -> list[str]:
        """Audiences accepted on access tokens: current plus legacy hosts.

        Returns:
            ``mcp_resource_url`` followed by ``<legacy base>/api/mcp`` for
            each legacy base.
        """
        return [
            self.mcp_resource_url,
            *(f"{base}/api/mcp" for base in self.legacy_bases),
        ]

    @property
    def mcp_resource_url(self) -> str:
        """RFC 8707 resource identifier (audience) for MCP access tokens.

        The MCP endpoint is mounted at ``/api/mcp`` under the issuer
        origin. Access tokens are bound to this exact string and a token
        presented to a different resource is rejected by
        ``PulseOAuthProvider.load_access_token``.

        Returns:
            ``<issuer base>/api/mcp``.
        """
        return f"{self.mcp_issuer_base}/api/mcp"

    @field_validator("reactive_effort")
    @classmethod
    def _check_reactive_effort(cls, value: str) -> str:
        # Fail at startup: a typo here would otherwise 400 every generation,
        # which only shows up as silently `failed` rows.
        effort = value.strip().lower()
        if effort not in REACTIVE_EFFORT_LEVELS:
            allowed = ", ".join(sorted(REACTIVE_EFFORT_LEVELS - {""}))
            raise ValueError(f"REACTIVE_EFFORT must be one of {allowed}, or blank")
        return effort


settings = Settings()
