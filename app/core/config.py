"""Application settings.

All configuration — and especially every secret — is loaded here from the
environment. Nothing else in the codebase may read os.environ directly, and no
secret is ever hardcoded (Golden rule #4, Security rule 5.6).
"""

from __future__ import annotations

from enum import StrEnum
from functools import lru_cache

from pydantic import Field, PostgresDsn, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Environment(StrEnum):
    LOCAL = "local"
    STAGING = "staging"
    PRODUCTION = "production"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # Runtime ----------------------------------------------------------------
    environment: Environment = Environment.LOCAL
    debug: bool = False
    log_level: str = "INFO"

    # Database ---------------------------------------------------------------
    database_url: PostgresDsn = Field(
        default=PostgresDsn("postgresql+asyncpg://pms_app:change-me@localhost:5432/pms"),
    )
    db_pool_size: int = 10
    db_max_overflow: int = 5
    db_echo: bool = False
    # Pre-ping verifies a pooled connection before use (one extra round-trip).
    # Keep True with a DB that suspends/drops idle conns; set False once the
    # compute is kept warm to shave a round-trip per request.
    db_pool_pre_ping: bool = True
    db_pool_recycle_seconds: int = 280  # retire conns before Neon's idle cutoff
    # Apply Alembic migrations to head on startup. On by default in local dev so
    # editing a model + reload never leaves the DB behind (the recurring "column
    # does not exist" 500). Off elsewhere to avoid multi-instance migration
    # races; opt in with AUTO_MIGRATE=true.
    auto_migrate: bool = False

    # Human auth — Better Auth (Next.js) issues short-lived asymmetric JWTs.
    # We verify them against its JWKS endpoint; we never share a symmetric secret
    # with the client and never accept an HS-downgraded or `none` token (5.2).
    better_auth_jwks_url: str = "http://localhost:3000/api/auth/jwks"
    better_auth_issuer: str = "http://localhost:3000"
    better_auth_audience: str = "http://localhost:3000"
    better_auth_jwt_algorithm: str = "EdDSA"

    # Legacy symmetric primitives — kept for internally-minted tokens and their
    # unit tests. NOT used in the human request path (that is Better Auth JWKS).
    jwt_secret: str = Field(default="change-me", min_length=8)
    jwt_issuer: str = "https://accounts.google.com"
    jwt_audience: str = "change-me"
    jwt_algorithm: str = "HS256"
    jwt_access_ttl_seconds: int = 900
    google_oidc_client_id: str = "change-me"

    # Session cookie ---------------------------------------------------------
    session_cookie_name: str = "pms_session"
    cookie_secure: bool = True
    cookie_domain: str | None = None

    # Agent ingest -----------------------------------------------------------
    agent_token_pepper: str = Field(default="change-me", min_length=8)
    agent_ingest_rate_per_minute: int = 120
    # Max tolerated skew between an agent's claimed timestamp and server time
    # before the sample is flagged (not dropped) — see Security rule 5.4.
    agent_max_clock_skew_seconds: int = 300

    # HR webhook -------------------------------------------------------------
    hr_webhook_secret: str = Field(default="change-me", min_length=8)
    hr_webhook_ip_allowlist: str = ""

    # Biometric attendance webhook -------------------------------------------
    # The on-prem connector (office PC) signs each punch batch with this shared
    # secret (HMAC), exactly like the HR webhook. Separate IP allowlist since the
    # office PC is a distinct source from the HR system.
    biometric_webhook_secret: str = Field(default="change-me", min_length=8)
    biometric_ip_allowlist: str = ""

    # --- workspaces -------------------------------------------------------- #
    # The workspace a request falls back to when it does not name one: every
    # agent, HR webhook and biometric push that existed before Avora had more
    # than one workspace. They keep working untouched, and a second workspace
    # is reached only by asking for it explicitly.
    primary_workspace_slug: str = "optiminastic"

    # Quick Meet — one-click Google Meet + Slack share -----------------------
    # Uses a Google Workspace service account with domain-wide delegation, so the
    # backend creates a Calendar event (with a Meet link) on behalf of whoever
    # clicks (no per-user OAuth) and Google emails the invite to the attendees.
    # The feature stays off until both SA fields are set.
    # Delegation scope required: https://www.googleapis.com/auth/calendar.events
    google_sa_client_email: str = ""
    google_sa_private_key: str = ""  # PEM from the service-account JSON
    google_sa_token_uri: str = "https://oauth2.googleapis.com/token"  # noqa: S105 (URL, not a secret)
    # Optional: always create meetings as this Workspace user (else the caller).
    google_meet_impersonate_subject: str = ""
    # Default invitees are per-employee (stored in the DB), not a global env list.
    quick_meet_duration_minutes: int = 30
    slack_webhook_url: str = ""  # Slack Incoming Webhook for the team channel

    # Circle (HR system) - server-to-server reads of one employee's pay, bank
    # details and documents (Circle's /api/internal/avora/*). Both empty = off:
    # the Compensation "Import from Circle" and Circle documents simply hide.
    circle_api_url: str = ""  # e.g. https://api.circle.optiminastic.com
    circle_api_secret: str = ""  # Circle's AVORA_API_SECRET
    # Circle's web app, for the "Edit in Circle" links on the fields Circle
    # owns (pay, bank, personal details). Not a secret.
    circle_app_url: str = "https://circle.optiminastic.com"
    quick_meet_message: str = "{starter} started a quick meeting. Join now: {url}"

    # Env Sync (App Store app) -----------------------------------------------
    # Fernet key(s) used to encrypt project `.env` content at rest. Newest first;
    # whitespace/comma-separated to support rotation via MultiFernet. The feature
    # refuses to store/serve secrets until this is set. Generate with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    envsync_fernet_key: str = ""

    @property
    def envsync_enabled(self) -> bool:
        return bool(self.envsync_fernet_key.strip())

    # Bank-detail PII encryption ---------------------------------------------
    # Fernet key(s) used to encrypt employee bank account numbers at rest
    # (Security rule 5.6). Same format/rotation rules as `envsync_fernet_key`;
    # if left empty it falls back to `envsync_fernet_key` so existing prod
    # deployments encrypt out of the box. Generate a dedicated one with:
    #   python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"
    bank_fernet_key: str = ""

    @property
    def bank_crypto_key(self) -> str:
        """The active PII key: the dedicated one, else the Env Sync key."""
        return self.bank_fernet_key.strip() or self.envsync_fernet_key.strip()

    # The unpacked extension, served from Avora so nobody has to be sent to a
    # file share to install it. Relative to the repo root in development; set
    # explicitly in a deploy whose image does not include the directory, and
    # the download simply 404s if it is not there.
    # The built Avora Chrome extension (meetings + browser agent), refreshed
    # from `ext/` with `pnpm build && pnpm ship`. Inside the repo so the image
    # carries it: the old sibling `../agent-extension` never reached production.
    agent_extension_path: str = "extension"

    # Agent integrations ---------------------------------------------------------
    # Composio holds each person's OAuth connections and exposes other
    # products' actions behind one API. Unset, the agent simply has no
    # integration tools and the Integrations screen says so.
    composio_api_key: str = ""
    # Where Composio sends the browser after somebody connects an account.
    agent_integrations_return_url: str = "http://localhost:3000/dashboard/agent"

    # Agent worker -------------------------------------------------------------
    # The plan hands runs from the API to a separate process through
    # `agent_runs`. While this is off the API drives a run inline on the
    # request, which is honest for the Avora tools (milliseconds) and stops
    # being so the moment a browser is involved.
    agent_worker_enabled: bool = False
    agent_tick_seconds: float = 10.0

    # Agent run transcripts ---------------------------------------------------
    # Fernet key(s) for the saved conversation on `agent_runs`. That column is
    # the employee's own words plus whatever the agent read on their screen -
    # the most sensitive thing the agent writes - so a database dump must not
    # be a transcript. Falls back to the Env Sync key, like `bank_fernet_key`.
    agent_fernet_key: str = ""

    @property
    def agent_crypto_key(self) -> str:
        return self.agent_fernet_key.strip() or self.envsync_fernet_key.strip()

    # Access (tech asset passwords and API keys) -----------------------------
    # Fernet key(s) encrypting the secrets HR and admins store against a tech
    # asset. Same format and rotation rules as `envsync_fernet_key`; empty falls
    # back to it, so a deployment that already runs Env Sync works at once.
    access_fernet_key: str = ""

    @property
    def access_crypto_key(self) -> str:
        """The active Access key: the dedicated one, else the Env Sync key."""
        return self.access_fernet_key.strip() or self.envsync_fernet_key.strip()

    # Transactional email + invitations --------------------------------------
    # Provider switch: "sendgrid" (HTTP API) or "smtp" (e.g. Gmail). The SMTP_*
    # fields apply only when email_provider == "smtp"; sendgrid_api_key only when
    # it is "sendgrid". Everything goes through EmailService, so switching the
    # provider needs no call-site changes.
    email_provider: str = "sendgrid"
    sendgrid_api_key: str = Field(default="change-me", min_length=8)
    email_from: str = "no-reply@signalor.ai"
    email_from_name: str = "Avora"
    # SMTP transport (used when email_provider == "smtp").
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_starttls: bool = True

    # A shared HR mailbox BCC'd on the HR-relevant transactional mail (joiners,
    # leave, resignations, probation, forms, reimbursement decisions, payroll),
    # so HR holds the same record the employee got without being a named
    # recipient on it. Empty disables the copy entirely.
    #
    # BCC, not CC: the employee does not need HR's address on their leave
    # rejection, and a visible HR line invites a reply-all that bypasses the
    # workflow the app is there to run.
    #
    # Deliberately NOT copied: EOD reports and the birthday / anniversary /
    # festival / holiday broadcasts. Those are daily and org-wide, and routing
    # them here would bury the mail HR actually has to act on.
    #
    # Transport config, so it lives with the other mail settings rather than in
    # a DB settings row: `EmailService` is constructed from `Settings` alone in
    # the API and in all five schedulers, and giving it a DB read would mean a
    # query before every send in every worker.
    hr_notification_email: str = ""

    @property
    def hr_copy_address(self) -> str:
        """The HR mailbox, or empty when no copy should be sent."""
        return self.hr_notification_email.strip()

    @property
    def uses_smtp(self) -> bool:
        return self.email_provider.strip().lower() == "smtp"

    # Where invite links point (the Next.js app), e.g. {app}/invite/<token>.
    app_base_url: str = "http://localhost:3000"
    invite_token_pepper: str = Field(default="change-me", min_length=8)
    invite_ttl_hours: int = 168  # 7 days

    # Object storage (S3) — screenshot images live here, not in Postgres, so the
    # DB stays small and image reads come straight from S3. When unset the app
    # falls back to storing image bytes in the `screenshots.image` column.
    aws_region: str = ""
    aws_bucket_name: str = ""
    aws_access_key_id: str = ""
    aws_secret_access_key: str = ""
    s3_url_ttl_seconds: int = 300  # presigned GET lifetime
    s3_key_prefix: str = "screenshots"
    # Nested under the IAM-allowed `Avora/` prefix (the avora-app user's policy
    # grants `Avora/*`, not a bare `workspace-files/*`).
    s3_workspace_prefix: str = "Avora/workspace-files"  # shared-drive blobs

    @property
    def s3_enabled(self) -> bool:
        return bool(self.aws_bucket_name and self.aws_region)

    # End-of-Day reports (OpenRouter LLM) ------------------------------------
    # Off by default — when on, each present employee's day (tasks + activity +
    # screenshot OCR *text*, never images) is summarised by an LLM via OpenRouter
    # into a draft the employee reviews/approves before it emails their manager +
    # admins. Image bytes never leave; we never log the prompt or the key (5.6).
    openrouter_api_key: str = ""
    openrouter_base_url: str = "https://openrouter.ai/api/v1"
    eod_model: str = ""  # OpenRouter model id, e.g. "anthropic/claude-sonnet-4.5"
    # Agent chat (the browser-agent plan's chat panel, phase 0 slice). Only the
    # conversation: no tools, no browser, no run state. Falls back to `eod_model`
    # so a workspace that already has OpenRouter configured gets a working chat
    # without a second env var.
    agent_chat_model: str = ""
    # Hard cap per reply, so one runaway answer cannot drain the key.
    agent_chat_max_tokens: int = 1024

    # Admin "API credit" card: below this many USD remaining, the balance reads
    # as low (and admins are notified once when it first drops under).
    llm_credit_low_threshold_usd: float = 5.0
    eod_enabled: bool = False
    # Two local (attendance-policy tz, = IST for this org) clock times:
    #  • DRAFT at 16:30 — generate each present employee's draft and notify them
    #    to review/edit; it auto-sends at the send time.
    #  • SEND at 18:00 — email the (edited-or-as-is) report to the reporting
    #    manager, then mail admins each department's rollup (once per day).
    # The 16:30→18:00 gap is the employee's review window.
    eod_report_hour: int = 16  # local hour drafts are generated
    eod_report_minute: int = 30  # local minute drafts are generated (→ 4:30 PM IST)
    eod_send_hour: int = 18  # local hour drafts auto-send to the reporting manager
    eod_send_minute: int = 0  # local minute (→ 6:00 PM IST)
    eod_ocr_char_budget: int = 12000  # cap concatenated OCR text fed to the LLM
    # Cap on the ordered window-title timeline fed to the LLM. Far smaller
    # than the OCR budget because a timeline is already a summary: one
    # thrashing day must not crowd the rest of the prompt out.
    eod_timeline_char_budget: int = 2000
    eod_concurrency: int = 5  # max simultaneous LLM calls when generating drafts

    # EOD vision — opt-in. When on, a few representative screenshots per employee
    # per day are sent to a vision-capable model to extract on-screen work context
    # (apps, projects, what they're doing), which is merged with OCR text into the
    # EOD draft. This is a deliberate change from text-only: screenshot *images*
    # now leave to the model for these sampled frames. Off by default; the per-frame
    # result is cached on the row so a re-run never re-bills vision.
    eod_vision_enabled: bool = False
    eod_vision_model: str = ""  # vision-capable OpenRouter id; falls back to eod_model
    eod_vision_sample_max: int = 8  # representative frames analyzed per employee/day

    @property
    def effective_eod_vision_model(self) -> str:
        return self.eod_vision_model or self.eod_model

    @property
    def eod_vision_active(self) -> bool:
        """Vision can run: the switch is on, plus an API key and a (vision) model."""
        return bool(
            self.eod_vision_enabled and self.openrouter_api_key and self.effective_eod_vision_model
        )

    # Overdue-task escalation: a worker makes a slipping task progressively
    # louder instead of waiting for someone to notice it. At the manager/admin
    # thresholds the person is added as a COLLABORATOR (so the task enters their
    # scope and they can act on it), not merely emailed. Each tier fires once -
    # see TaskEscalationService. Off by default: it adds people to tasks, so it
    # should be switched on deliberately.
    task_escalation_enabled: bool = False
    task_escalation_tick_seconds: int = 3600  # hourly is ample for day-grained tiers
    task_escalation_warn_after_days: int = 1  # overdue this long ⇒ warn the assignee
    task_escalation_manager_after_days: int = 3  # ⇒ add the reporting manager
    task_escalation_admin_after_days: int = 6  # ⇒ add an admin

    # Task recurrence (worker/task_recurrence_scheduler.py): regenerates daily,
    # weekly and monthly tasks, which `cadence` has described but nothing has
    # ever acted on. Off by default: switching it on against 509 existing
    # recurring tasks starts creating work, so it is a deliberate act.
    task_recurrence_enabled: bool = False
    task_recurrence_tick_seconds: int = 3600  # hourly; the dates are day-grained

    # Founder Meetings scheduler (worker/meeting_scheduler.py): retries
    # bookings the calendar refused, reminds people a meeting is starting, and
    # closes meetings whose time has passed. Off by default - a company that
    # has not named a CEO has nothing for it to do.
    meeting_scheduler_enabled: bool = False
    meeting_scheduler_tick_seconds: int = 300  # five minutes

    # Untracked-work detection (app/services/untracked_work_service.py): reads
    # OCR'd screen text, matches it against the work-entity catalog, and raises
    # a task where somebody is demonstrably working on a project with nothing
    # tracking it.
    #
    # OFF BY DEFAULT, and this flag matters more than the others here: it is
    # the only thing in Avora that writes a task into somebody's list with no
    # human in the loop. Measured on the live catalog, 3 of 8 entities cannot
    # be matched at all and 35% of matches are ambiguous, so switching this on
    # before the catalog is filled in would mostly produce silence punctuated
    # by the occasional wrong guess.
    untracked_detection_enabled: bool = False

    # Forms scheduler (worker/forms_scheduler.py): sends the onboarding forms on
    # their day and chases buddy forms still waiting for a buddy. Day-grained,
    # so hourly is plenty; re-running is harmless.
    forms_tick_seconds: int = 3600

    # Auto-checkout: a worker closes work sessions left open past the office
    # window (someone forgot to check out), stamping the time their PC last showed
    # activity (≈ when it turned off) and emailing them. "PC is off" = no activity
    # for `auto_checkout_idle_grace_minutes`.
    auto_checkout_enabled: bool = False
    auto_checkout_tick_seconds: int = 900  # 15 min between sweeps
    auto_checkout_idle_grace_minutes: int = 30  # quiet this long ⇒ treat PC as off
    # Don't auto-close TODAY's forgotten sessions until this local time, nor until
    # `auto_checkout_after_work_end_minutes` past the org's work-end, whichever is
    # later. The two together guarantee a real buffer: when the office window
    # itself ends at 5 PM, a bare 5 PM trigger leaves none, and the sweep starts
    # closing people the same minute their day ends. Prior days are always closed.
    auto_checkout_hour: int = 17
    auto_checkout_minute: int = 0
    auto_checkout_after_work_end_minutes: int = 120

    # Celebrations: greetings go out at a civil hour, not whenever the worker
    # first notices the date has changed. Midnight is when a naive daily job
    # fires, and a 00:05 "happy birthday" reads as automated.
    celebrations_hour: int = 12
    celebrations_minute: int = 0

    # Monitoring retention: prune `activity_samples` and `screenshots` (with their
    # S3 blobs) older than this many days — nothing else is deleted. Both run once
    # a day at `activity_purge_hour` (local).
    activity_retention_days: int = 30
    screenshot_retention_days: int = 30
    activity_purge_hour: int = 3
    # Personal browsing privacy: the ONE employee (by work email) allowed to
    # curate a personal list of domains that are hidden from the Browsing tab for
    # everyone — a deliberately single-owner escape hatch, not an org feature.
    # Empty disables the capability entirely (no one can manage a hidden list).
    private_browsing_owner_email: str = "tech1@optiminastic.com"
    # Shared secret for the external-cron trigger (POST /eod/cron) — lets a free
    # scheduler (GitHub Actions, cron-job.org) run the tick without a user JWT,
    # for hosts (e.g. Render free) that can't run an always-on worker. Endpoint
    # is disabled while unset.
    eod_cron_secret: str = ""

    @property
    def eod_configured(self) -> bool:
        return bool(self.eod_enabled and self.openrouter_api_key and self.eod_model)

    @property
    def eod_secrets_present(self) -> bool:
        """The env half of "can EOD run": LLM key + model. The on/off switch and
        the schedule now live in the DB (`eod_settings`, editable in Settings), so
        the worker/cron gate on this plus the DB `enabled` flag, not `eod_enabled`."""
        return bool(self.openrouter_api_key and self.eod_model)

    # Task paste-import parsing (OpenRouter LLM) -----------------------------
    # Turns a pasted blob ("Tushar -\n  do X\n  do Y\nGeneral -\n  do Z") into
    # structured tasks with assignees matched to the caller's visible roster.
    # Falls back to the EOD model so it works wherever EOD is already configured.
    task_parse_model: str = ""

    @property
    def effective_task_parse_model(self) -> str:
        return self.task_parse_model or self.eod_model

    @property
    def task_parse_configured(self) -> bool:
        return bool(self.openrouter_api_key and self.effective_task_parse_model)

    @property
    def effective_agent_chat_model(self) -> str:
        """The model the agent chat uses: its own, else whatever EOD is on."""
        return self.agent_chat_model or self.eod_model

    @property
    def agent_chat_ready(self) -> bool:
        return bool(self.openrouter_api_key and self.effective_agent_chat_model)

    # CORS -------------------------------------------------------------------
    cors_origins: str = "http://localhost:3000"

    @field_validator("cors_origins", "hr_webhook_ip_allowlist", "biometric_ip_allowlist")
    @classmethod
    def _strip(cls, value: str) -> str:
        return value.strip()

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]

    @property
    def circle_configured(self) -> bool:
        return bool(self.circle_api_url.strip() and self.circle_api_secret.strip())

    @property
    def hr_ip_allowlist(self) -> list[str]:
        return [ip.strip() for ip in self.hr_webhook_ip_allowlist.split(",") if ip.strip()]

    @property
    def biometric_ip_list(self) -> list[str]:
        return [ip.strip() for ip in self.biometric_ip_allowlist.split(",") if ip.strip()]

    @property
    def quick_meet_configured(self) -> bool:
        return bool(self.google_sa_client_email and self.google_sa_private_key)

    @property
    def is_production(self) -> bool:
        return self.environment is Environment.PRODUCTION

    @property
    def should_auto_migrate(self) -> bool:
        """Auto-migrate in local dev, or anywhere AUTO_MIGRATE is explicitly set."""
        return self.auto_migrate or self.environment is Environment.LOCAL

    def assert_production_safe(self) -> None:
        """Fail fast on insecure production config (called from the app factory)."""
        if not self.is_production:
            return
        problems: list[str] = []
        if self.debug:
            problems.append("DEBUG must be false in production")
        if not self.cookie_secure:
            problems.append("COOKIE_SECURE must be true in production")
        for name, value in (
            ("JWT_SECRET", self.jwt_secret),
            ("AGENT_TOKEN_PEPPER", self.agent_token_pepper),
            ("HR_WEBHOOK_SECRET", self.hr_webhook_secret),
            ("BIOMETRIC_WEBHOOK_SECRET", self.biometric_webhook_secret),
            ("INVITE_TOKEN_PEPPER", self.invite_token_pepper),
        ):
            if value == "change-me":
                problems.append(f"{name} still has its placeholder value")
        # Validate only the transport that is actually in use.
        if self.uses_smtp:
            if not self.smtp_host:
                problems.append("SMTP_HOST must be set when EMAIL_PROVIDER=smtp")
            if not self.smtp_username:
                problems.append("SMTP_USERNAME must be set when EMAIL_PROVIDER=smtp")
        elif self.sendgrid_api_key == "change-me":
            problems.append("SENDGRID_API_KEY still has its placeholder value")
        if self.jwt_algorithm.lower() == "none":
            problems.append("JWT 'none' algorithm is forbidden")
        if problems:
            raise RuntimeError("Insecure production configuration: " + "; ".join(problems))


@lru_cache
def get_settings() -> Settings:
    """Cached settings singleton. Import this, never instantiate Settings directly."""
    return Settings()
