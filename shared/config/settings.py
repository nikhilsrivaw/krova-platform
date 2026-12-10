"""
Configuration for the Krova platform.

One settings object for every service - API, workers and voice - so a value
means the same thing everywhere. Anything secret comes from the environment;
nothing secret has a default.
"""

from functools import lru_cache
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        case_sensitive=False,
        extra="ignore",
    )

    # ── Runtime ──────────────────────────────────────────────────────────────
    environment: Literal["development", "staging", "production"] = Field(
        default="development", alias="ENVIRONMENT"
    )
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        default="INFO", alias="LOG_LEVEL"
    )
    # What customers say is kept out of the logs ("[42 chars]" instead) unless this is switched on for a while to
    # debug a call. Phone numbers and email addresses are always masked (shared/utils/logging.py).
    log_customer_text: bool = Field(default=False, alias="LOG_CUSTOMER_TEXT")
    app_version: str = Field(default="0.1.0", alias="APP_VERSION")

    # Public origin this service is reachable at. Used for webhook callbacks
    # and OAuth redirects, so it must match what Meta and Google have on file.
    public_base_url: str = Field(default="", alias="PUBLIC_BASE_URL")

    # ── Database ─────────────────────────────────────────────────────────────
    database_url: str = Field(alias="DATABASE_URL")

    db_pool_size: int = Field(default=10, alias="DB_POOL_SIZE")
    db_max_overflow: int = Field(default=5, alias="DB_MAX_OVERFLOW")
    db_echo: bool = Field(default=False, alias="DB_ECHO")

    @field_validator("database_url")
    @classmethod
    def _require_async_driver(cls, v: str) -> str:
        # SQLAlchemy needs the driver named explicitly; a plain postgresql://
        # URL silently selects psycopg2 and then fails on the first await.
        if v.startswith("postgresql://"):
            return v.replace("postgresql://", "postgresql+asyncpg://", 1)
        return v

    # ── Auth ─────────────────────────────────────────────────────────────────
    # We issue our own tokens. No external identity provider.
    jwt_secret: str = Field(alias="JWT_SECRET")
    jwt_algorithm: str = Field(default="HS256", alias="JWT_ALGORITHM")
    access_token_ttl_minutes: int = Field(default=30, alias="ACCESS_TOKEN_TTL_MINUTES")
    refresh_token_ttl_days: int = Field(default=30, alias="REFRESH_TOKEN_TTL_DAYS")

    # Encrypts channel credentials at rest. Fernet key, 44 chars base64.
    encryption_key: str = Field(alias="ENCRYPTION_KEY")
    # Earlier keys, comma separated, kept only to READ what was stored with them while a key is being rotated
    # (scripts/rotate_encryption_key.py). Everything new is encrypted with ENCRYPTION_KEY.
    encryption_keys_old: str = Field(default="", alias="ENCRYPTION_KEYS_OLD")

    # ── Meta (WhatsApp + Instagram) ──────────────────────────────────────────
    meta_app_id: str = Field(default="", alias="META_APP_ID")
    meta_app_secret: str = Field(default="", alias="META_APP_SECRET")
    meta_webhook_verify_token: str = Field(default="", alias="META_WEBHOOK_VERIFY_TOKEN")
    # Embedded Signup requires v25.0 or later.
    meta_api_version: str = Field(default="v25.0", alias="META_API_VERSION")
    # Facebook Login for Business -> Configurations. WhatsApp's Embedded
    # Signup configuration - its own permission set, distinct from the
    # Instagram one below.
    meta_config_id: str = Field(default="", alias="META_CONFIG_ID")
    # A separate Facebook Login for Business Configuration for Instagram
    # messaging - instagram_basic/instagram_manage_messages/pages_show_list/
    # etc. Facebook Login for Business does not accept a raw scope= param;
    # the permission set has to be pre-built as a Configuration in the
    # dashboard and referenced by this id instead, or Meta rejects the
    # requested scopes as invalid even when they're spelled correctly.
    instagram_fb_config_id: str = Field(default="", alias="INSTAGRAM_FB_CONFIG_ID")

    # "Instagram API with Instagram Login" issues its own separate app
    # identity - its own id and secret, distinct from meta_app_id/secret
    # above. A webhook for Instagram messaging/comments is signed with
    # THIS secret, not the main app's - conflating the two would make every
    # Instagram webhook signature check fail.
    meta_instagram_app_id: str = Field(default="", alias="META_INSTAGRAM_APP_ID")
    meta_instagram_app_secret: str = Field(default="", alias="META_INSTAGRAM_APP_SECRET")

    # ── Media hosting (S3) ───────────────────────────────────────────────────
    # Publicly-readable bucket - Instagram's content-publish API fetches
    # media from a URL it calls out to, not from a direct upload. See
    # shared/integrations/media_storage.py's own docstring.
    aws_access_key_id: str = Field(default="", alias="AWS_ACCESS_KEY_ID")
    aws_secret_access_key: str = Field(default="", alias="AWS_SECRET_ACCESS_KEY")
    aws_s3_bucket: str = Field(default="", alias="AWS_S3_BUCKET")
    aws_s3_region: str = Field(default="", alias="AWS_S3_REGION")

    # Google Calendar sync - a business's own OAuth Client, created once in
    # Google Cloud Console (Calendar API enabled + an OAuth consent screen).
    # Same "code ships now, feature works once this is set" pattern as the
    # Meta credentials above - a real-world setup step, not a code blocker.
    google_calendar_client_id: str = Field(default="", alias="GOOGLE_CALENDAR_CLIENT_ID")
    google_calendar_client_secret: str = Field(default="", alias="GOOGLE_CALENDAR_CLIENT_SECRET")
    google_calendar_redirect_uri: str = Field(default="", alias="GOOGLE_CALENDAR_REDIRECT_URI")
    # Zoho Books (server-based app). Secrets come from the environment only.
    zoho_client_id: str = Field(default="", alias="ZOHO_CLIENT_ID")
    zoho_client_secret: str = Field(default="", alias="ZOHO_CLIENT_SECRET")
    zoho_accounts_domain: str = Field(default="https://accounts.zoho.in", alias="ZOHO_ACCOUNTS_DOMAIN")
    zoho_api_domain: str = Field(default="https://www.zohoapis.in", alias="ZOHO_API_DOMAIN")
    # Empty = derived from PUBLIC_BASE_URL. Must match the redirect URI registered in Zoho.
    zoho_redirect_uri: str = Field(default="", alias="ZOHO_REDIRECT_URI")
    # The subdomain a business forwards portal lead emails to. Its MX record
    # points at this server's own Postfix (self-hosted, not a SaaS inbound
    # provider), which pipes each message to /webhooks/email-leads.
    email_leads_domain: str = Field(default="leads.krova.space", alias="EMAIL_LEADS_DOMAIN")
    # Must match, character for character, what is registered in Meta's
    # dashboard as this app's OAuth Redirect URI - the token exchange call
    # is rejected otherwise, and the two are configured completely separately.
    instagram_redirect_uri: str = Field(default="", alias="INSTAGRAM_REDIRECT_URI")
    # Separate from the one above - this flow goes through the main app's
    # Facebook Login for Business, a different OAuth dialog entirely, and
    # Meta requires its own registered redirect URI matching exactly.
    instagram_fb_redirect_uri: str = Field(default="", alias="INSTAGRAM_FB_REDIRECT_URI")

    # Where a browser lands after the Instagram Business Login round trip -
    # a page under the actual dashboard, not the API itself, since the API
    # has nothing to show a human.
    frontend_base_url: str = Field(default="https://krova.space", alias="FRONTEND_BASE_URL")
    # The installable app's own origin. Google sign-in from the app returns
    # here instead of the marketing/desktop site.
    app_base_url: str = Field(default="https://app.krova.space", alias="APP_BASE_URL")

    # PayU: the business paying KROVA (plans and wallet top-ups). env=test uses PayU's
    # sandbox. The gateway fee is added on top of a top-up so the wallet gets the full
    # credit: 2% fee + 18% GST on that fee = 2.36%.
    payu_key: str = Field(default="", alias="PAYU_KEY")
    payu_salt: str = Field(default="", alias="PAYU_SALT")
    payu_env: str = Field(default="test", alias="PAYU_ENV")
    payu_fee_pct: float = Field(default=2.36, alias="PAYU_FEE_PCT")
    # A test coupon: the first plan month costs Rs 1 (AutoPay then charges the full price). Empty = off.
    test_coupon_code: str = Field(default="", alias="TEST_COUPON_CODE")
    # ISO date (e.g. 2026-11-15). Businesses CREATED on/after it must have a paid plan; earlier
    # ones are never restricted. Empty = no business is ever restricted for not subscribing.
    billing_enforced_from: str = Field(default="", alias="BILLING_ENFORCED_FROM")

    # India data residency for a connected number. Kept because we want it,
    # but NOT currently applied: passing data_localization_region to
    # /register is rejected on v21.0+, and local storage can now only be
    # changed while a number is unregistered. Revisit when onboarding a
    # client for whom residency is contractual.
    whatsapp_data_localization_region: str = Field(
        default="IN", alias="WHATSAPP_DATA_LOCALIZATION_REGION"
    )

    # ── Anthropic ────────────────────────────────────────────────────────────
    anthropic_api_key: str = Field(default="", alias="ANTHROPIC_API_KEY")
    # Anything a caller waits on. Measured ~0.78s to first token.
    claude_fast_model: str = Field(
        default="claude-haiku-4-5-20251001", alias="CLAUDE_FAST_MODEL"
    )
    # Overnight analysis, where quality matters more than latency.
    claude_deep_model: str = Field(
        default="claude-sonnet-5", alias="CLAUDE_DEEP_MODEL"
    )
    # How much louder the agent's voice is made on a call, in dB (0 = as Sarvam sends it, at most 12). See
    # shared/channels/voice/loudness.py; callers found it too quiet as sent.
    voice_tts_gain_db: float = Field(default=6.0, alias="VOICE_TTS_GAIN_DB")
    # Plivo's calls-at-once for the whole account, all businesses together (50, per Plivo support 2026-11-07), and
    # how many of those campaigns must leave free for people calling in. See shared/channels/voice/capacity.py.
    voice_concurrent_call_limit: int = Field(default=50, alias="VOICE_CONCURRENT_CALL_LIMIT")
    voice_inbound_reserve: int = Field(default=15, alias="VOICE_INBOUND_RESERVE")
    # Shadow-testing a cheaper model on real traffic, per task - see
    # shared/ai/router.py. JSON, e.g.
    #   {"extract_signals": {"model": "claude-haiku-4-5", "rate": 1.0}}
    # Empty (the default) = no shadow calls at all, no extra spend.
    ai_shadow_routes: str = Field(default="", alias="AI_SHADOW_ROUTES")
    # Live routing: which task answers from which non-Anthropic model. JSON, e.g.
    #   {"extract_signals": "bedrock:minimax.minimax-m2.5"}
    # Empty = everything on Claude. Voice tasks are never routed (see client.py).
    ai_live_routes: str = Field(default="", alias="AI_LIVE_ROUTES")
    # Seconds a WhatsApp/Instagram reply waits for more lines, so "BCA" / "fees" / "kitni hai" get one reply, not three.
    reply_gather_seconds: float = Field(default=4.0, alias="REPLY_GATHER_SECONDS")
    # Reuse a reply when the model would read exactly the same input again the same day (shared/ai/reply_cache.py).
    reply_cache_enabled: bool = Field(default=True, alias="REPLY_CACHE_ENABLED")
    # Text replies get only the rules for features the business uses, and the website chat its own rules instead of the
    # phone call's (shared/ai/agent.py text_rules / web_rules). Off until scripts/reply_model_score.py "#old" is checked.
    reply_prompt_trim: bool = Field(default=False, alias="REPLY_PROMPT_TRIM")
    # The website chat's own rules (agent.web_rules) instead of the phone call's. Separate from the above: scored on its
    # own, since the voice guard holds back more of its longer replies.
    reply_web_prompt: bool = Field(default=False, alias="REPLY_WEB_PROMPT")
    # The knowledge pick reads the always-read cards by heading only (context.known_topics), not in full: they are about
    # half its prompt and the reply reads them anyway. Off until scripts/pick_score.py "#brief" is checked.
    pick_known_brief: bool = Field(default=False, alias="PICK_KNOWN_BRIEF")
    # The background AI that remembers customers: reading each conversation for promises, signals and quotations
    # (services/workers/analyse.py) and the nightly customer summaries (compress_profiles). Off = messages and records
    # are still stored, nothing is derived from them. Per type there is also read_for_promises / customer_profiles.
    customer_memory_ai: bool = Field(default=True, alias="CUSTOMER_MEMORY_AI")
    # Non-Anthropic providers allowed to receive customer conversations,
    # comma-separated ("sarvam,gemini"). Add one only after its training
    # opt-out, DPA and sub-processor listing are confirmed - see
    # shared/ai/providers.py. Empty = Anthropic only.
    ai_approved_providers: str = Field(default="", alias="AI_APPROVED_PROVIDERS")
    # Paid-tier Gemini API key, for the gemini provider. Never a free-tier
    # key: the free tier trains on content.
    gemini_api_key: str = Field(default="", alias="GEMINI_API_KEY")
    # Long-term Bedrock API key (AWS console → Bedrock → API keys), for the
    # bedrock provider. Mumbai-hosted models only; see providers.py.
    bedrock_api_key: str = Field(default="", alias="BEDROCK_API_KEY")
    # Web Push (VAPID) keys for the app's notifications - generate once with
    # `npx web-push generate-vapid-keys` or pywebpush; keep the private key
    # secret. Empty = push is off and nothing is sent.
    vapid_public_key: str = Field(default="", alias="VAPID_PUBLIC_KEY")
    vapid_private_key: str = Field(default="", alias="VAPID_PRIVATE_KEY")
    vapid_subject: str = Field(default="mailto:support@krova.space", alias="VAPID_SUBJECT")
    # The model the in-app "Ask KROVA" chat uses. Must be a non-Anthropic
    # provider route (Claude is reserved for voice). Refused until that
    # provider is approved - see shared/ai/providers.py.
    owner_ask_model: str = Field(default="bedrock:deepseek.v3.2", alias="OWNER_ASK_MODEL")
    # The model that turns an owner command into a tool call (Mode A). Same rule as
    # owner_ask_model: a non-Anthropic provider, refused until it is approved.
    owner_command_model: str = Field(default="bedrock:deepseek.v3.2", alias="OWNER_COMMAND_MODEL")

    # ── Google / Microsoft (email channels) ──────────────────────────────────
    google_client_id: str = Field(default="", alias="GOOGLE_CLIENT_ID")
    google_client_secret: str = Field(default="", alias="GOOGLE_CLIENT_SECRET")
    microsoft_client_id: str = Field(default="", alias="MICROSOFT_CLIENT_ID")
    microsoft_client_secret: str = Field(default="", alias="MICROSOFT_CLIENT_SECRET")

    # ── Voice (added when the voice service ships) ───────────────────────────
    plivo_auth_id: str = Field(default="", alias="PLIVO_AUTH_ID")
    plivo_auth_token: str = Field(default="", alias="PLIVO_AUTH_TOKEN")
    sarvam_api_key: str = Field(default="", alias="SARVAM_API_KEY")

    # Two shared, Krova-level credentials (not per-business) - see
    # shared/integrations/postmark.py's own docstring for why this is a
    # platform-level credential like plivo_auth_token above, rather than
    # a per-business ChannelConnection. Postmark itself splits these:
    # the account token manages sender signatures (X-Postmark-Account-
    # Token, confirmed via Postmark's own docs), the server token sends
    # mail (X-Postmark-Server-Token) - genuinely two different
    # credentials, not one reused twice.
    postmark_account_token: str = Field(default="", alias="POSTMARK_ACCOUNT_TOKEN")
    postmark_server_token: str = Field(default="", alias="POSTMARK_SERVER_TOKEN")

    # Login/registration OTP - two separate, Krova-level delivery channels,
    # neither tied to any business's own connections. Gmail SMTP rather than
    # Postmark for email (chosen for this low-volume, non-customer-facing
    # use - see shared/integrations/gmail_smtp.py's own docstring); a
    # dedicated Plivo number (not any business's own subaccount number) for
    # the voice-call channel, dialled with the parent Plivo account
    # (plivo_auth_id/token above) via shared/channels/voice/plivo_client.py's
    # existing parent_auth().
    gmail_smtp_email: str = Field(default="", alias="GMAIL_SMTP_EMAIL")
    gmail_smtp_app_password: str = Field(default="", alias="GMAIL_SMTP_APP_PASSWORD")
    otp_voice_from_number: str = Field(default="", alias="OTP_VOICE_FROM_NUMBER")
    # Where a Help-page ticket is emailed (through the same Gmail account as OTPs - a handful a day, to our own
    # inbox). Blank = no email; tickets are in the admin panel either way.
    support_email: str = Field(default="support@aqirox.com", alias="SUPPORT_EMAIL")

    # A Krova-owned, Postmark-verified sender address used ONLY for
    # internal-ops alerts to a business's own staff (e.g. the escalation
    # failsafe's email fallback, shared/care/escalation_failsafe.py) -
    # never customer-facing, so it doesn't need a per-business
    # EmailSendConnection the way a business's own outbound mail does.
    # Must be verified as a sender signature in Krova's own Postmark
    # account (via postmark_account_token above) before use, same
    # requirement postmark.send_email's own docstring already states for
    # any From address.
    notifications_from_email: str = Field(default="", alias="NOTIFICATIONS_FROM_EMAIL")

    # Comma-separated. Empty in production by default was the bug this
    # replaced - it silently blocked every browser request to the API with
    # no origin allowed at all, discovered only once something was actually
    # deployed for the first time.
    cors_allowed_origins_raw: str = Field(
        default="https://krova.space,https://www.krova.space,https://app.krova.space", alias="CORS_ALLOWED_ORIGINS"
    )

    @property
    def cors_allowed_origins(self) -> list[str]:
        if self.is_development:
            return ["http://localhost:3000"]
        return [o.strip() for o in self.cors_allowed_origins_raw.split(",") if o.strip()]

    # ── Limits ───────────────────────────────────────────────────────────────
    api_rate_limit_per_minute: int = Field(default=120, alias="API_RATE_LIMIT_PER_MINUTE")
    webhook_rate_limit_per_minute: int = Field(
        default=1000, alias="WEBHOOK_RATE_LIMIT_PER_MINUTE"
    )

    # ── Platform operator ─────────────────────────────────────────────────────
    # Gates the handful of cross-business admin endpoints (140/160-series
    # number request queue) that exist for Krova's own operator, not any
    # business. A single email check rather than a new cross-tenant role
    # system - appropriate while there is exactly one such operator and
    # this is used at low volume. Empty by default, which is what makes
    # every admin-gated endpoint refuse everyone until this is set.
    platform_admin_email: str = Field(default="", alias="PLATFORM_ADMIN_EMAIL")
    # Who may sign in to the /admin panel: "email|salt|pbkdf2hash,email|salt|pbkdf2hash". Never plain
    # passwords. Made by `python -m scripts.admin_panel_users`. Empty = the admin panel login is off.
    admin_panel_users: str = Field(default="", alias="ADMIN_PANEL_USERS")

    @property
    def is_development(self) -> bool:
        return self.environment == "development"

    @property
    def is_production(self) -> bool:
        return self.environment == "production"

    @property
    def graph_base_url(self) -> str:
        return f"https://graph.facebook.com/{self.meta_api_version}"

    @property
    def instagram_graph_base_url(self) -> str:
        # A different host from graph_base_url above, not a typo - "Instagram
        # API with Instagram Login" runs on its own host, separate from the
        # main Graph API WhatsApp uses.
        return f"https://graph.instagram.com/{self.meta_api_version}"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]


settings = get_settings()
