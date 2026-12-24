"""
Database models (tables).

IMPORTANT MULTI-TENANT DESIGN NOTE:
Even though Stage 1 only ever has ONE restaurant, every table below
(except Restaurant itself) includes a `restaurant_id` foreign key.
This means that later, when we support multiple restaurants, we do NOT
need to redesign the database — we just start inserting rows with
different restaurant_id values, and the existing queries already filter
by restaurant_id. This is the "future-proofing" the user asked for.
"""

from datetime import datetime

from sqlalchemy import BigInteger, Column, Index, Integer, String, Float, Boolean, ForeignKey, Text, Date, Time, DateTime, UniqueConstraint, false, text, true
from sqlalchemy.orm import relationship
from .database import Base


class Restaurant(Base):
    __tablename__ = "restaurants"

    id = Column(Integer, primary_key=True, index=True)
    name = Column(String, nullable=False)
    address = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    email = Column(String, nullable=False)
    map_link = Column(String, nullable=True)
    parking_notes = Column(String, nullable=True)
    # Total seats available at any one time — the basis for the
    # capacity-based overlap check in app/booking.py. Not per-table;
    # see that module's docstring for why.
    seating_capacity = Column(Integer, nullable=False, default=40)

    opening_hours = relationship("OpeningHours", back_populates="restaurant")
    menu_items = relationship("MenuItem", back_populates="restaurant")
    faqs = relationship("FAQ", back_populates="restaurant")
    bookings = relationship("Booking", back_populates="restaurant")


class OpeningHours(Base):
    __tablename__ = "opening_hours"
    # One row per (restaurant, day) — enforced at the DB level (Stage 3
    # Step 4) as a backstop against a check-then-insert race in the
    # opening-hours creation endpoint (see routers/admin.py), not just an
    # application-level check.
    __table_args__ = (UniqueConstraint("restaurant_id", "day_of_week", name="uq_opening_hours_restaurant_day"),)

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    day_of_week = Column(String, nullable=False)  # e.g. "Monday"
    open_time = Column(String, nullable=True)     # e.g. "12:00" (null if closed)
    close_time = Column(String, nullable=True)    # e.g. "22:00" (null if closed)
    is_closed = Column(Boolean, default=False)

    restaurant = relationship("Restaurant", back_populates="opening_hours")


class MenuItem(Base):
    __tablename__ = "menu_items"

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    category = Column(String, nullable=False)      # e.g. "Starters"
    name = Column(String, nullable=False)
    description = Column(Text, nullable=True)
    price = Column(Float, nullable=False)
    dietary_tags = Column(String, nullable=True)   # e.g. "vegetarian, gluten-free"
    # Receptionist Task 14: set by staff ("available" / "sold_out"). The AI
    # says a sold-out item can't be had and place_order refuses it.
    availability = Column(String(20), nullable=False, default="available", server_default="available")

    restaurant = relationship("Restaurant", back_populates="menu_items")


class FAQ(Base):
    __tablename__ = "faqs"

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    question = Column(String, nullable=False)
    answer = Column(Text, nullable=False)

    restaurant = relationship("Restaurant", back_populates="faqs")


class Booking(Base):
    __tablename__ = "bookings"

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    customer_name = Column(String, nullable=False)
    phone = Column(String, nullable=False)
    email = Column(String, nullable=False)
    booking_date = Column(Date, nullable=False, index=True)
    booking_time = Column(Time, nullable=False)
    party_size = Column(Integer, nullable=False)
    status = Column(String, nullable=False, default="confirmed")  # "confirmed" | "cancelled"
    notes = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    # Set once the booking-confirmation email has actually been sent
    # (see app/booking_notifications.py) — NULL means "not sent yet",
    # which is also the correct meaning for every pre-existing row.
    # Doubles as the idempotency guard preventing a duplicate send.
    confirmation_sent_at = Column(DateTime, nullable=True)

    restaurant = relationship("Restaurant", back_populates="bookings")


class AdminUser(Base):
    """
    A restaurant-scoped admin identity (Stage 3 Step 3 — multi-tenant
    authorization). This is separate from, and does not replace, the
    platform-superadmin ADMIN_API_KEY/ADMIN_API_KEY_PREVIOUS env vars
    (see app/auth.py) — those remain a config-only identity with implicit
    access to every restaurant, used for platform operations like
    onboarding a restaurant or issuing its first AdminUser. Rows here are
    for day-to-day admins scoped to one or more specific restaurants.

    Only a hash of the issued API key is ever stored (see
    app/admin_keys.py) — the plaintext is returned exactly once, at
    creation or rotation time, and is not recoverable afterwards.
    key_id is a public, non-secret lookup handle (indexed) so verifying
    a key doesn't require scanning and comparing against every row.

    Jantar SaaS Phase 2 (customer signup/login — see app/routers/signup.py
    and app/routers/auth_login.py) adds three nullable columns so the
    SAME row can also serve as a human login identity, instead of a
    parallel "customer" table: `email`/`password_hash`/
    `password_updated_at`. Every pre-existing row (platform-issued,
    key-only admins) simply has all three NULL — nothing about the
    existing key_id/key_hash authentication path changes or reads them.

    `password_hash` is Argon2id (see app/password_hashing.py), NOT the
    sha256 scheme app/admin_keys.py uses for key_hash above — sha256 is
    only safe there because that input is a high-entropy secret this
    backend generates itself (see that module's own docstring); a
    human-chosen password needs a real, slow, memory-hard KDF instead.

    Changing/resetting the password revokes every AdminSession for this
    user server-side (app/sessions.py:revoke_all_sessions sets
    revoked_at, in the same transaction as the new hash). As an
    independent second check, app/sessions.py also rejects any session
    created before `password_updated_at`, so even a revocation bug could
    not let a pre-reset session keep working.
    """
    __tablename__ = "admin_users"

    id = Column(Integer, primary_key=True, index=True)
    key_id = Column(String, unique=True, nullable=False, index=True)
    key_hash = Column(String, nullable=False)
    label = Column(String, nullable=False)
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    email = Column(String, nullable=True, unique=True, index=True)
    password_hash = Column(String, nullable=True)
    password_updated_at = Column(DateTime, nullable=True)
    # Platform-level role for a DATABASE-backed platform administrator
    # (see app/roles.py:PLATFORM_ROLES). NULL for every restaurant user.
    # Deliberately settable ONLY by a manual, documented SQL procedure —
    # no API endpoint anywhere writes this column, so no restaurant user
    # can ever be elevated (or elevate themselves) through the API. The
    # pre-existing ADMIN_API_KEY env-var superadmin keeps working exactly
    # as before, independent of this column.
    platform_role = Column(String, nullable=True)

    restaurant_access = relationship(
        "AdminRestaurantAccess", back_populates="admin_user", cascade="all, delete-orphan"
    )
    sessions = relationship(
        "AdminSession", back_populates="admin_user", cascade="all, delete-orphan"
    )


class AdminRestaurantAccess(Base):
    """One (admin_user, restaurant) grant. An AdminUser may have several
    of these (multi-restaurant admin); the unique constraint prevents
    duplicate grants of the same restaurant to the same admin user.

    `role` (Phase 1 RBAC foundation — see app/roles.py) is deliberately
    on the GRANT, not on AdminUser itself: the same person can be Owner
    at one restaurant and e.g. Manager at another, so role is a property
    of "this admin's relationship to this one restaurant," never a
    global attribute of the admin identity. Enforced at the application
    layer only (see app/roles.py:ROLES), the same convention this
    project already uses for Booking.status/Conversation.channel/
    Subscription.status — not a DB CHECK constraint, so a new allowed
    role never needs a migration. Defaults to "owner": every grant this
    codebase creates today (platform-onboarded admins, and Phase 2's own
    self-signup activation) is an owner-level grant; the staff roles
    (manager/front_desk/kitchen_staff/waiter/accountant) exist as a
    foundation a later phase's feature routers can start checking via
    app/roles.py:require_role — nothing in Phase 1 itself has a feature
    surface that actually differs by those roles yet.
    """
    __tablename__ = "admin_restaurant_access"
    __table_args__ = (UniqueConstraint("admin_user_id", "restaurant_id", name="uq_admin_restaurant_access"),)

    id = Column(Integer, primary_key=True, index=True)
    admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=False, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    role = Column(String, nullable=False, default="owner")
    created_at = Column(DateTime, default=datetime.utcnow)

    admin_user = relationship("AdminUser", back_populates="restaurant_access")
    restaurant = relationship("Restaurant")


class Conversation(Base):
    """
    A persisted /chat conversation (Stage 3 Step 5; Stage 3 Step 6B adds
    the WhatsApp channel). Two identifiers, two trust boundaries:
      - `id` (the normal integer PK) is used internally and by the
        authenticated admin surface (routers/conversations.py), exactly
        like every other resource's id.
      - `public_token` is the ONLY identifier ever exposed to or
        accepted from the unauthenticated /chat endpoint. It is not an
        authentication mechanism — it identifies no user and grants no
        admin privilege — but it must be unguessable (see
        app/conversations.py's generation, same style as
        app/admin_keys.py) because on a public, unauthenticated surface
        a small sequential integer would let anyone enumerate other
        customers' conversations by incrementing a request field. A
        WhatsApp conversation still gets one (every other admin/
        persistence code path already assumes one exists), but it is
        never handed to the WhatsApp customer — that channel's identity
        is external_id, not public_token.

    No status/lifecycle field: nothing in the current stateless
    request/response chat flow can detect "this conversation is over,"
    so adding one now would have zero consumers. `channel` ("web" or,
    since Stage 3 Step 6B, "whatsapp") is the one deliberate forward-
    looking column from Step 5, seeding the WhatsApp integration without
    a later backfill-guess migration.

    `external_id` (Stage 3 Step 6B) is the channel's own identifier for
    who this conversation is with — for WhatsApp, the customer's E.164
    phone number (see app/phone.py) — nullable because "web" conversations
    have no such external identity. The composite index below is what
    app/conversations.get_or_create_whatsapp_conversation() queries to
    resolve "does this restaurant already have a recent conversation with
    this WhatsApp customer".
    """
    __tablename__ = "conversations"
    __table_args__ = (
        Index("ix_conversations_restaurant_id_updated_at", "restaurant_id", "updated_at"),
        Index(
            "ix_conversations_restaurant_channel_external",
            "restaurant_id", "channel", "external_id",
        ),
        Index("ix_conversations_restaurant_needs_attention", "restaurant_id", "needs_attention"),
    )

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    public_token = Column(String, unique=True, nullable=False, index=True)
    channel = Column(String, nullable=False, default="web")
    external_id = Column(String, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    # AI Receptionist Task 4 — human staff handoff (see app/staff_handoff.py).
    # needs_attention: an open handoff staff have not resolved yet.
    # handoff_email_status: what happened to the staff email for the
    # CURRENT handoff — "scheduled" | "sent" | "failed" |
    # "no_verified_recipient" | "not_configured" | "rate_limited".
    needs_attention = Column(Boolean, nullable=False, default=False, server_default=false())
    handoff_count = Column(Integer, nullable=False, default=0, server_default="0")
    handoff_reason = Column(String(40), nullable=True)
    handoff_summary = Column(String(500), nullable=True)
    handoff_requested_at = Column(DateTime, nullable=True)
    handoff_email_status = Column(String(40), nullable=True)
    handoff_email_at = Column(DateTime, nullable=True)
    handoff_resolved_at = Column(DateTime, nullable=True)

    restaurant = relationship("Restaurant")
    messages = relationship(
        "Message", back_populates="conversation", cascade="all, delete-orphan",
        order_by="Message.created_at",
    )


class Message(Base):
    """
    One turn of a persisted conversation. Only "user" and "assistant"
    roles are ever stored (enforced in schemas.py, matching the
    project's existing convention of Literal-enforcing role at the
    application layer rather than a DB CHECK constraint — see
    schemas.ChatMessage). The system/context block is deliberately
    NEVER persisted here: knowledge.build_restaurant_context() is
    rebuilt fresh from live data on every /chat call, so replaying a
    stored copy would silently go stale the moment menu/hours/FAQs
    change — exactly what this project's "never invent facts" policy
    exists to prevent.

    Write-once: a Message is never edited after creation, so unlike
    Conversation it needs no updated_at.

    `external_message_id` (Stage 3 Step 6B) holds Meta's own WhatsApp
    message id (the incoming customer message only — there is no
    equivalent id for our own outbound reply). It is nullable (web chat
    messages have none) but globally unique when present: Meta can and
    does redeliver webhook events, and this is what lets
    app/whatsapp_processing.py detect "we've already handled this exact
    message" before ever calling Gemini or attempting a booking again.
    """
    __tablename__ = "messages"
    __table_args__ = (Index("ix_messages_conversation_id_created_at", "conversation_id", "created_at"),)

    id = Column(Integer, primary_key=True, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id", ondelete="CASCADE"), nullable=False, index=True)
    role = Column(String, nullable=False)  # "user" | "assistant"
    content = Column(Text, nullable=False)
    triggered_tool_call = Column(Boolean, nullable=False, default=False)
    external_message_id = Column(String, unique=True, nullable=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    conversation = relationship("Conversation", back_populates="messages")


class WhatsAppNumber(Base):
    """
    Maps one Meta WhatsApp Business `phone_number_id` to one restaurant
    (Stage 3 Step 6B). v1 architecture: exactly one WhatsApp number per
    restaurant (uq restaurant_id below), and phone_number_id is globally
    unique — the same number can't be mapped to two restaurants.

    This is the ONLY way a webhook payload's phone_number_id is ever
    turned into a restaurant_id (see app/whatsapp_processing.py); an
    unrecognised phone_number_id resolves to no restaurant and the
    message is dropped, never defaulted to another restaurant.

    Deliberately no per-restaurant access token here — v1 uses one
    platform-wide Meta app and WHATSAPP_ACCESS_TOKEN (app/config.py) for
    every restaurant's number, so there is nothing sensitive to protect
    on this row beyond the identifiers themselves.
    """
    __tablename__ = "whatsapp_numbers"

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, unique=True, index=True)
    phone_number_id = Column(String, nullable=False, unique=True, index=True)
    display_phone_number = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    restaurant = relationship("Restaurant")


class WidgetConfig(Base):
    """
    Public-facing widget branding/config for a restaurant (Stage 4 Phase
    A — Production Customer Widget). One per restaurant (v1) — same
    "one per restaurant" shape as WhatsAppNumber above.

    `widget_key` (see app/widget_keys.py) is the only identifier a
    future customer-facing widget will ever carry — it is public (safe
    to sit in plain HTML), high-entropy, and non-sequential, but it is
    NOT a secret and grants no admin privilege: it only ever resolves to
    this one restaurant's public branding/config, never to anything
    behind X-Admin-API-Key. This phase only adds the table and
    restaurant-scoped admin management of it — nothing yet reads
    widget_key from an unauthenticated request (that's a later, separate
    phase: a public GET /widget/{widget_key}/config endpoint).

    All branding fields are nullable/defaulted — a restaurant can have a
    row here with nothing customized yet, and the eventual public
    surface falls back to sensible generated defaults (e.g. a welcome
    message built from the restaurant's own name) rather than requiring
    every field to be filled in before the widget can be used at all.
    """
    __tablename__ = "widget_configs"

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, unique=True, index=True)
    widget_key = Column(String, nullable=False, unique=True, index=True)
    welcome_message = Column(Text, nullable=True)
    primary_language = Column(String, nullable=False, default="en-GB")
    logo_url = Column(String, nullable=True)
    accent_color = Column(String, nullable=True)
    booking_enabled = Column(Boolean, nullable=False, default=True)
    # Receptionist Task 12: customers may place collection orders through the
    # AI channels. Opt-in (off by default) — see app/orders.py.
    ordering_enabled = Column(Boolean, nullable=False, default=False, server_default=false())
    is_active = Column(Boolean, nullable=False, default=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    restaurant = relationship("Restaurant")
    allowed_origins = relationship(
        "WidgetAllowedOrigin", back_populates="widget_config", cascade="all, delete-orphan",
        order_by="WidgetAllowedOrigin.created_at",
    )


class WidgetAllowedOrigin(Base):
    """
    One browser origin a restaurant's widget may be embedded on (Stage 4
    Phase D — strict per-restaurant CORS). A WidgetConfig may have zero
    or more of these; zero means "not yet locked down" — see
    app/widget_cors.py for what that means for a real browser request
    (fail closed, not fail open).

    `origin` is stored EXACTLY as a browser's Origin header would send
    it — "scheme://host[:port]", lowercased, no path/query/fragment/
    trailing slash — validated at write time (see
    schemas.WidgetAllowedOriginCreate) so this table can never contain a
    value that wouldn't exact-match a real request. No wildcard
    subdomains in v1: "https://example.com" and "https://www.example.com"
    are two separate rows, not one pattern.

    The unique constraint is scoped to (widget_config_id, origin), not
    origin alone — the same literal origin (e.g. a shared local-dev
    address like "http://127.0.0.1:5500") can legitimately be registered
    by multiple different restaurants without conflict.
    """
    __tablename__ = "widget_allowed_origins"
    __table_args__ = (
        UniqueConstraint("widget_config_id", "origin", name="uq_widget_allowed_origins_config_origin"),
    )

    id = Column(Integer, primary_key=True, index=True)
    widget_config_id = Column(Integer, ForeignKey("widget_configs.id"), nullable=False, index=True)
    origin = Column(String, nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow)

    widget_config = relationship("WidgetConfig", back_populates="allowed_origins")


class Subscription(Base):
    """
    Jantar SaaS Phase 1 (billing, schema only — see app/plans.py for the
    plan catalog this references and this migration's docstring for the
    backfill). One row per restaurant (Restaurant is the v1 billing
    anchor — no separate Account/Organization layer; see that migration
    for the full rationale), the same "one row per tenant" shape already
    used by WhatsAppNumber and WidgetConfig above.

    Nothing in the application reads or enforces any field on this table
    yet: no endpoint, no admin UI, no usage limiting. It exists purely so
    every restaurant has a real, backfilled subscription row before any
    of that is added in a later phase — onboarding a brand-new restaurant
    does not yet create one automatically (see routers/platform_admin.py:
    create_restaurant), which is a deliberate, separately-tracked gap for
    that later phase, not an oversight here.

    billing_provider is the provider-agnostic seam: it is nullable
    (meaning "no payment provider wired yet, manually managed") so that
    every other field and every future caller of this table works
    identically regardless of which provider (if any) is eventually
    plugged in behind it — nothing outside a future billing-integration
    module should ever need to branch on billing_provider's value.

    status mirrors typical payment-provider webhook vocabulary
    ("trialing"/"active"/"past_due"/"canceled") deliberately, to minimise
    translation logic once a real provider's webhooks exist — enforced at
    the application layer only, exactly like Booking.status and
    Conversation.channel, not a DB CHECK constraint, so a new allowed
    value never needs a migration.
    """
    __tablename__ = "subscriptions"

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, unique=True, index=True)
    plan_code = Column(String, nullable=False, default="starter")
    status = Column(String, nullable=False, default="active")
    billing_provider = Column(String, nullable=True)
    provider_customer_id = Column(String, nullable=True, index=True)
    provider_subscription_id = Column(String, nullable=True, index=True)
    # The specific provider price/plan identifier this subscription is
    # currently on (e.g. Paddle's "pri_..." id) -- added for Jantar SaaS
    # Phase 4 (Paddle webhook provisioning, see app/paddle_webhooks.py),
    # which is also what maps to plan_code via
    # app/paddle_webhooks.py:PADDLE_PRICE_ID_TO_PLAN_CODE. Nullable for
    # the same reason billing_provider is: every restaurant already has a
    # row before any provider is wired.
    provider_price_id = Column(String, nullable=True)
    current_period_end = Column(DateTime, nullable=True)
    cancel_at_period_end = Column(Boolean, nullable=False, default=False)
    created_at = Column(DateTime, default=datetime.utcnow)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow)

    restaurant = relationship("Restaurant")


class SubscriptionEvent(Base):
    """
    Append-only audit trail for subscription changes (Jantar SaaS Phase
    1), the same write-once shape as Message above. Nothing writes to
    this table yet — it exists now so the schema is in place before a
    later phase's manual plan-management endpoints and, eventually, a
    payment provider's webhook handler both have one obvious place to
    record what happened, without needing another migration to add it.

    payload is free-form (nullable Text) rather than a typed column set,
    since its shape will vary by event_type and, once a real provider is
    wired, needs to hold that provider's own raw webhook body for
    support/debugging — not parsed or trusted here, just retained.
    """
    __tablename__ = "subscription_events"
    __table_args__ = (Index("ix_subscription_events_restaurant_id_created_at", "restaurant_id", "created_at"),)

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    event_type = Column(String, nullable=False)
    payload = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    restaurant = relationship("Restaurant")


class PaddleWebhookEvent(Base):
    """
    Raw Paddle webhook notification log (Jantar SaaS Phase 4 — Paddle
    webhook provisioning; see app/paddle_webhooks.py). One row per
    notification Paddle delivers, keyed by Paddle's own unique event_id
    so a redelivered notification (Paddle retries any non-2xx response)
    is recognised and never reapplied.

    Deliberately a SEPARATE table from SubscriptionEvent, not a reuse of
    it: SubscriptionEvent.restaurant_id is NOT NULL because it is a
    restaurant's own audit trail, but a Paddle notification can arrive
    with no deterministic way (yet) to know which restaurant, if any, it
    belongs to — this codebase has no self-signup/customer-account flow
    and the current Paddle Checkout call (frontend/pricing.html) does not
    pass any customData, so restaurant_id is nullable here for exactly
    that reason (see app/paddle_webhooks.py's module docstring for the
    full explanation and what a future phase needs to add to close this
    gap). Once a notification IS resolved to a restaurant, a matching
    SubscriptionEvent row is also written (app/paddle_webhooks.py), so a
    restaurant's own event history never needs to know this table
    exists.

    occurred_at (Paddle's own event timestamp, distinct from created_at
    here) and provider_subscription_id together let
    app/paddle_webhooks.py detect a notification that describes an
    OLDER subscription state than one already applied, and skip
    re-applying it — Paddle does not guarantee webhook delivery order.

    payload is the raw JSON body, retained for audit/support/debugging,
    exactly like SubscriptionEvent.payload.
    """
    __tablename__ = "paddle_webhook_events"
    __table_args__ = (
        Index("ix_paddle_webhook_events_provider_subscription_id_occurred_at",
              "provider_subscription_id", "occurred_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    event_id = Column(String, nullable=False, unique=True, index=True)
    event_type = Column(String, nullable=False)
    occurred_at = Column(DateTime, nullable=True)
    provider_subscription_id = Column(String, nullable=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=True, index=True)
    applied = Column(Boolean, nullable=False, default=False)
    payload = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)

    restaurant = relationship("Restaurant")


class PendingSignup(Base):
    """
    Jantar SaaS Phase 2 (self-service restaurant signup — see
    app/routers/signup.py). One row per signup ATTEMPT, bookkeeping only
    — deliberately a separate table from Restaurant/Subscription, not
    new columns on either, so the cleanup job described below (and every
    other piece of signup-flow bookkeeping) never has to touch tenant
    data directly.

    The restaurant/subscription a signup creates are real rows from the
    moment of signup (Subscription.status="pending" — see
    app/subscriptions.py), but inert: no AdminUser/AdminRestaurantAccess
    exists for it until activation succeeds (see
    app/account_provisioning.py), so the existing admin API surface
    cannot reach it at all before then, and
    app/subscription_enforcement.py's ACTIVE_SERVICE_STATUSES already
    blocks AI service for any non-active/trialing status independent of
    that.

    Token fields (email_verification_token_hash/activation_token_hash):
    only a sha256 hash of each token is ever stored — same "never store
    the plaintext" rule as app/admin_keys.py's key_hash, and for the
    same reason (the raw token is a bearer credential as soon as it
    exists). Looked up by computing sha256(presented_token) and querying
    for a matching hash — a plain indexed equality lookup, not a
    secret-comparison loop, so no constant-time compare is needed here
    (unlike app/auth.py's key checks, which compare a short, fixed set
    of real secrets against one presented value every request).
    *_verified_at/*_activated_at double as the single-use marker: a
    token is consumed via one atomic
    `UPDATE ... WHERE id=:id AND x_at IS NULL` (see app/signup_tokens.py)
    — row count 1 means THIS request legitimately consumed it, closing
    the replay/race window a read-then-write check would leave open.

    activation_status/_attempts/_lease_token/_lease_expires_at/
    next_attempt_at implement the transactional outbox for the
    activation email (see app/account_provisioning.py's module
    docstring for the full claim/lease/idempotency-key design) —
    "not_needed" until a webhook actually transitions this signup's
    Subscription from pending to active, at which point it becomes
    "queued" and the outbox sweep takes over.

    owner_email (always stored lowercased — see app/routers/signup.py)
    has a partial unique index scoped to rows whose email is still
    UNVERIFIED — at most one open, unverified attempt per email at a
    time. This lets the same email legitimately own several restaurants
    over time (each later attempt starts once the earlier one is
    verified), while closing the concurrent-duplicate-signup race: two
    requests racing to create an unverified attempt for the same email
    cannot both commit, and the loser's IntegrityError is handled as a
    dedupe (resend), the same established idiom OpeningHours'
    UniqueConstraint already uses as a check-then-insert backstop.
    """
    __tablename__ = "pending_signups"
    __table_args__ = (
        Index(
            "uq_pending_signups_unverified_owner_email",
            "owner_email",
            unique=True,
            sqlite_where=text("email_verified_at IS NULL"),
            postgresql_where=text("email_verified_at IS NULL"),
        ),
    )

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, unique=True, index=True)
    owner_email = Column(String, nullable=False, index=True)

    email_verification_token_hash = Column(String, nullable=False, index=True)
    email_verification_expires_at = Column(DateTime, nullable=False)
    email_verified_at = Column(DateTime, nullable=True)

    # Issued when the email is verified; authorizes ONLY
    # POST /signup/{id}/start-checkout for this one inert pending
    # restaurant until payment (no session exists yet at that point).
    # Hash-only storage, like every other token here.
    checkout_access_token_hash = Column(String, nullable=True, index=True)
    checkout_access_expires_at = Column(DateTime, nullable=True)
    # Review fix H1: a random per-signup reference, issued once at email
    # verification and passed to Paddle as custom_data.signup_reference.
    # Unlike the 15-minute checkout_token it does NOT expire, so a webhook
    # Paddle delivers late (retries after an outage, a slow buyer) still
    # associates with this signup. Only its sha256 is stored. It can only
    # ever link a Paddle subscription to THIS still-unlinked pending
    # restaurant (see app/paddle_webhooks.py:_resolve_restaurant_id).
    checkout_reference_hash = Column(String, nullable=True, unique=True, index=True)
    # Review fix H2: set the first time checkout starts. A signup that has
    # entered checkout is never auto-deleted (app/signup_cleanup.py) —
    # money may have changed hands; it needs reconciliation, not deletion.
    checkout_started_at = Column(DateTime, nullable=True)

    activation_token_hash = Column(String, nullable=True, index=True)
    activation_expires_at = Column(DateTime, nullable=True)
    activated_at = Column(DateTime, nullable=True)

    # Transactional outbox state (app/account_provisioning.py).
    # "not_needed" | "queued" | "sending" | "sent" | "failed" | "uncertain"
    # "failed"    = automation stopped; provider definitely did not accept.
    # "uncertain" = automation stopped; provider MAY have accepted (a
    #               timeout after the request was sent, a 5xx, or a
    #               worker lost mid-send) and the idempotency window no
    #               longer protects a blind retry. Manual recovery only.
    activation_status = Column(String, nullable=False, default="not_needed")
    activation_attempts = Column(Integer, nullable=False, default=0)
    activation_lease_token = Column(String, nullable=True)
    activation_lease_expires_at = Column(DateTime, nullable=True)
    next_attempt_at = Column(DateTime, nullable=True)
    activation_last_attempted_at = Column(DateTime, nullable=True)
    activation_queued_at = Column(DateTime, nullable=True)
    # Hardening Batch 2 (B2-4): how many times the CURRENT activation link
    # has been re-delivered by a manual resend. Part of the email's
    # Idempotency-Key (never of the token), so a resend sends a fresh email
    # with the SAME still-valid link instead of invalidating it.
    activation_delivery_seq = Column(Integer, nullable=False, default=0, server_default="0")
    # Start of the Resend idempotency window for the current event: the
    # first time a request for it could have reached the provider.
    activation_first_attempted_at = Column(DateTime, nullable=True)
    # Sticky for the current event: True once ANY attempt ended in an
    # outcome where the provider may have accepted the email.
    activation_outcome_uncertain = Column(Boolean, nullable=False, default=False)
    # Short operational code for the last failure (e.g. "timeout_after_send",
    # "http_422", "lease_expired") — never message content or PII.
    activation_last_error = Column(String, nullable=True)
    # Stable identifier for the Resend Idempotency-Key — generated once,
    # when this row first becomes "queued", and reused unchanged across
    # every attempt/worker/manual resend of this SAME logical email (see
    # app/account_provisioning.py). A genuinely new activation event
    # (new token, new email) gets a new PendingSignup-level value only
    # through an explicit reactivation flow, never implicitly.
    activation_event_id = Column(String, nullable=True)

    created_at = Column(DateTime, default=datetime.utcnow)

    restaurant = relationship("Restaurant")


class AdminSession(Base):
    """
    Database-backed, individually revocable login session for an
    AdminUser (Jantar SaaS Phase 2 — see app/sessions.py). Deliberately
    NOT a stateless signed token: a stateless token's only "revocation"
    mechanism would be its own expiry, which cannot support logout,
    logout-everywhere, or an admin killing one compromised session on
    demand — all explicitly required here.

    Built on the exact same opaque-secret shape already proven in this
    codebase for admin API keys (see app/admin_keys.py): a
    `{session_id}.{secret}` bearer value, only sha256(secret) ever
    stored. `session_id` is a public, non-secret, indexed lookup handle
    (same role as AdminUser.key_id) so verifying a session doesn't
    require scanning/comparing against every row.

    expires_at (fixed 24h lifetime from issuance — see app/sessions.py)
    and revoked_at (set by logout, logout-all, or a password change/
    reset) are both checked on every authenticated request; either one
    being "expired" is sufficient to reject it. last_seen_at and
    user_agent are informational only (a future "active sessions" view)
    and are never used to extend expires_at or to authorize anything —
    only expires_at/revoked_at do that.
    """
    __tablename__ = "admin_sessions"

    id = Column(Integer, primary_key=True, index=True)
    session_id = Column(String, unique=True, nullable=False, index=True)
    session_secret_hash = Column(String, nullable=False)
    admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=False, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    expires_at = Column(DateTime, nullable=False)
    revoked_at = Column(DateTime, nullable=True)
    last_seen_at = Column(DateTime, nullable=True)
    user_agent = Column(String, nullable=True)
    # Receptionist Task 19: set once this session has passed TOTP / recovery-code
    # MFA. Platform users (super admin, platform support) get no privileges
    # from a session until it is set (app/mfa.py, app/auth.py).
    mfa_verified_at = Column(DateTime, nullable=True)

    admin_user = relationship("AdminUser", back_populates="sessions")


class PasswordResetToken(Base):
    """
    Single-use, expiring password-reset token (Phase 1 — see
    app/routers/auth_login.py). Same storage rule as every other token in
    this codebase: only sha256(token) is stored (token_hash, unique,
    indexed for lookup). consumed_at is the single-use marker, set by one
    atomic conditional UPDATE (see app/signup_tokens.py:consume_token_row)
    — row count 1 means this request legitimately consumed it.

    Issuing a new reset token for a user marks every earlier unconsumed
    one consumed (superseded), so at most one reset link per user is ever
    live at a time.
    """
    __tablename__ = "password_reset_tokens"

    id = Column(Integer, primary_key=True, index=True)
    admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=False, index=True)
    token_hash = Column(String, nullable=False, unique=True, index=True)
    expires_at = Column(DateTime, nullable=False)
    consumed_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow)


class AuditEvent(Base):
    """
    Append-only security/audit trail (Phase 1 — see app/audit.py).

    restaurant_id and actor_admin_user_id are deliberately plain indexed
    integers, NOT foreign keys: an audit trail must outlive the rows it
    describes (e.g. app/signup_cleanup.py deleting an abandoned, never-
    paid pending restaurant must not be blocked by — or silently erase —
    the audit record of that signup having happened).

    `details` is a small JSON object of non-sensitive context. It must
    never contain a password, token, session secret, API key, or (for an
    unauthenticated/failed attempt) the submitted email address — see
    app/audit.py's record_audit_event, which is the only writer.
    """
    __tablename__ = "audit_events"
    __table_args__ = (
        Index("ix_audit_events_restaurant_id_created_at", "restaurant_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    action = Column(String, nullable=False, index=True)
    actor_type = Column(String, nullable=False)
    actor_admin_user_id = Column(Integer, nullable=True, index=True)
    restaurant_id = Column(Integer, nullable=True)
    details = Column(Text, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, index=True)


class TrustedDevice(Base):
    """
    A browser that has previously signed in successfully as this user
    (review fix M1 — see app/login_protection.py). It is identified by a
    random value in the HttpOnly `__Host-device` cookie; only sha256 of
    that value is stored.

    Purpose: per-account failed-login limits must not let an attacker who
    merely knows an owner's email lock the owner out. Failures from
    untrusted browsers are limited per account; a request presenting a
    valid trusted-device cookie for that same account is exempt from the
    per-account limit (it is still subject to per-IP limits, and the
    password is always verified). This is OWASP's "device cookie" defence.
    """
    __tablename__ = "trusted_devices"

    id = Column(Integer, primary_key=True, index=True)
    admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=False, index=True)
    device_hash = Column(String, nullable=False, unique=True, index=True)
    created_at = Column(DateTime, default=datetime.utcnow)
    last_used_at = Column(DateTime, nullable=True)
    expires_at = Column(DateTime, nullable=False)


# --- Receptionist Task 12: kitchen order management (see app/orders.py) ---

class Order(Base):
    """A customer's collection order, placed through an AI channel. Prices
    are copied from the menu at order time as an ESTIMATE; nothing is paid
    online (no payment processing exists for orders). `dedupe_key` makes a
    repeated request in the same conversation return the existing order."""
    __tablename__ = "orders"
    __table_args__ = (
        UniqueConstraint("restaurant_id", "dedupe_key", name="uq_orders_restaurant_dedupe_key"),
        Index("ix_orders_restaurant_status_created", "restaurant_id", "status", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=True)
    channel = Column(String(20), nullable=False)
    status = Column(String(20), nullable=False, default="new")
    customer_name = Column(String(200), nullable=False)
    phone = Column(String(40), nullable=False)
    email = Column(String(320), nullable=True)
    notes = Column(String(300), nullable=True)
    estimated_total = Column(Float, nullable=False, default=0)
    dedupe_key = Column(String(64), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, onupdate=datetime.utcnow, nullable=False)

    items = relationship("OrderItem", back_populates="order", cascade="all, delete-orphan",
                         order_by="OrderItem.id")
    events = relationship("OrderStatusEvent", back_populates="order", cascade="all, delete-orphan",
                          order_by="OrderStatusEvent.id")


class OrderItem(Base):
    """One line of an order: a snapshot of the menu item's name and price
    at order time, so later menu edits never rewrite history."""
    __tablename__ = "order_items"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False, index=True)
    menu_item_id = Column(Integer, ForeignKey("menu_items.id", ondelete="SET NULL"), nullable=True)
    name = Column(String(200), nullable=False)
    unit_price = Column(Float, nullable=False)
    quantity = Column(Integer, nullable=False)
    instructions = Column(String(200), nullable=True)

    order = relationship("Order", back_populates="items")


class OrderStatusEvent(Base):
    """Append-only status history: who moved the order to which status,
    when; and whether the customer was told (for the statuses that notify)."""
    __tablename__ = "order_status_events"

    id = Column(Integer, primary_key=True, index=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=False, index=True)
    from_status = Column(String(20), nullable=True)
    to_status = Column(String(20), nullable=False)
    actor_type = Column(String(30), nullable=False)
    actor_admin_user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    customer_notified_at = Column(DateTime, nullable=True)

    order = relationship("Order", back_populates="events")


# --- Customer support cases (Receptionist Task 13; see app/support.py) ---

SUPPORT_OPEN_STATUSES_SQL = "status NOT IN ('resolved', 'closed')"


class SupportCase(Base):
    """A customer's request for human help, created by the AI receptionist
    (or escalated from a conversation). At most ONE unresolved case per
    conversation (partial unique index), so repeated messages in the same
    conversation add to it instead of opening duplicates. `version` is
    bumped on every staff change; changes must name the version the staff
    member saw, so concurrent edits get a conflict instead of overwriting."""
    __tablename__ = "support_cases"
    __table_args__ = (
        Index("ix_support_cases_restaurant_status_updated", "restaurant_id", "status", "updated_at"),
        Index("uq_support_cases_open_conversation", "conversation_id", unique=True,
              sqlite_where=text(SUPPORT_OPEN_STATUSES_SQL), postgresql_where=text(SUPPORT_OPEN_STATUSES_SQL)),
    )

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    conversation_id = Column(Integer, ForeignKey("conversations.id"), nullable=True)
    channel = Column(String(20), nullable=False)
    customer_name = Column(String(200), nullable=True)
    customer_phone = Column(String(40), nullable=True)
    customer_email = Column(String(320), nullable=True)
    subject = Column(String(500), nullable=False)
    category = Column(String(40), nullable=False)
    priority = Column(String(10), nullable=False, default="normal")
    status = Column(String(30), nullable=False, default="new")
    assigned_admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=True)
    initial_message = Column(Text, nullable=True)
    version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    resolved_at = Column(DateTime, nullable=True)
    closed_at = Column(DateTime, nullable=True)

    messages = relationship("SupportCaseMessage", back_populates="case", cascade="all, delete-orphan",
                            order_by="SupportCaseMessage.id")
    events = relationship("SupportCaseEvent", back_populates="case", cascade="all, delete-orphan",
                          order_by="SupportCaseEvent.id")


class SupportCaseMessage(Base):
    """One entry in a case thread. kind: customer (from the customer),
    staff_reply and customer_update (meant for the customer; delivery_status
    says truthfully whether it reached them), internal_note (staff only —
    never shown or sent to the customer)."""
    __tablename__ = "support_case_messages"

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, ForeignKey("support_cases.id"), nullable=False, index=True)
    kind = Column(String(20), nullable=False)
    body = Column(Text, nullable=False)
    author_admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    delivery_status = Column(String(30), nullable=True)
    delivery_channel = Column(String(20), nullable=True)
    delivered_at = Column(DateTime, nullable=True)

    case = relationship("SupportCase", back_populates="messages")


class SupportCaseEvent(Base):
    """Append-only history: status, assignment and priority changes."""
    __tablename__ = "support_case_events"

    id = Column(Integer, primary_key=True, index=True)
    case_id = Column(Integer, ForeignKey("support_cases.id"), nullable=False, index=True)
    event_type = Column(String(20), nullable=False)
    from_value = Column(String(60), nullable=True)
    to_value = Column(String(60), nullable=True)
    actor_type = Column(String(30), nullable=False)
    actor_admin_user_id = Column(Integer, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)

    case = relationship("SupportCase", back_populates="events")


# --- Inventory (Receptionist Task 14; see app/inventory.py) -------------------
#
# Quantities are whole numbers of MILLIONTHS of the item's unit
# ("*_micro"), so arithmetic is exact on SQLite and PostgreSQL alike
# (2.5 kg = 2_500_000). Units: kg, g, litre, ml, piece.

class InventoryItem(Base):
    __tablename__ = "inventory_items"
    __table_args__ = (
        Index("uq_inventory_items_restaurant_sku", "restaurant_id", "sku", unique=True,
              sqlite_where=text("sku IS NOT NULL"), postgresql_where=text("sku IS NOT NULL")),
        Index("ix_inventory_items_restaurant_active", "restaurant_id", "is_active"),
    )

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    name = Column(String(200), nullable=False)
    category = Column(String(100), nullable=False)
    sku = Column(String(64), nullable=True)
    unit = Column(String(10), nullable=False)
    quantity_micro = Column(BigInteger, nullable=False, default=0, server_default="0")
    min_threshold_micro = Column(BigInteger, nullable=False, default=0, server_default="0")
    max_threshold_micro = Column(BigInteger, nullable=True)
    cost_per_unit = Column(Float, nullable=True)                # GBP per one `unit`, when known
    supplier_name = Column(String(200), nullable=True)
    supplier_contact = Column(String(320), nullable=True)
    is_active = Column(Boolean, nullable=False, default=True, server_default=true())
    # None (stock fine) / "low" / "out": the level staff were last alerted
    # about. Cleared when stock goes back above the threshold (re-arms).
    alert_level = Column(String(10), nullable=True)
    version = Column(Integer, nullable=False, default=1, server_default="1")
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class StockMovement(Base):
    """Append-only: never updated or deleted. A mistake is undone with a
    'reversal' movement that points at it (at most one per movement)."""
    __tablename__ = "stock_movements"
    __table_args__ = (
        UniqueConstraint("order_id", "inventory_item_id", "movement_type",
                         name="uq_stock_movements_order_item_type"),
        UniqueConstraint("reverses_movement_id", name="uq_stock_movements_reverses"),
        Index("ix_stock_movements_restaurant_created", "restaurant_id", "created_at"),
    )

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False)
    inventory_item_id = Column(Integer, ForeignKey("inventory_items.id"), nullable=False, index=True)
    movement_type = Column(String(20), nullable=False)   # received|adjustment|wastage|correction|usage|reversal
    quantity_delta_micro = Column(BigInteger, nullable=False)  # signed, in the item's unit
    entered_quantity = Column(String(40), nullable=False)      # exactly as entered, e.g. "1.5"
    entered_unit = Column(String(10), nullable=False)
    balance_after_micro = Column(BigInteger, nullable=False)
    reason = Column(String(500), nullable=True)
    order_id = Column(Integer, ForeignKey("orders.id"), nullable=True)
    purchase_reference = Column(String(100), nullable=True)
    reverses_movement_id = Column(Integer, ForeignKey("stock_movements.id"), nullable=True)
    actor_type = Column(String(30), nullable=False)
    actor_admin_user_id = Column(Integer, ForeignKey("admin_users.id"), nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class RecipeIngredient(Base):
    """How much of one inventory item ONE portion of a menu item uses —
    entered by staff, never guessed. A menu item without rows has no recipe:
    its stock use is recorded as unavailable."""
    __tablename__ = "recipe_ingredients"
    __table_args__ = (UniqueConstraint("menu_item_id", "inventory_item_id", name="uq_recipe_menu_item_ingredient"),)

    id = Column(Integer, primary_key=True, index=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    menu_item_id = Column(Integer, ForeignKey("menu_items.id", ondelete="CASCADE"), nullable=False, index=True)
    inventory_item_id = Column(Integer, ForeignKey("inventory_items.id"), nullable=False, index=True)
    quantity_micro = Column(BigInteger, nullable=False)          # in the inventory item's unit
    entered_quantity = Column(String(40), nullable=False)
    entered_unit = Column(String(10), nullable=False)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class OrderStockDeduction(Base):
    """One row per order whose ingredients were deducted — the primary key
    makes deduction happen at most once, however often it is retried."""
    __tablename__ = "order_stock_deductions"

    order_id = Column(Integer, ForeignKey("orders.id"), primary_key=True)
    restaurant_id = Column(Integer, ForeignKey("restaurants.id"), nullable=False, index=True)
    status = Column(String(20), nullable=False)                   # deducted | restored
    unmapped_items = Column(Text, nullable=True)                  # JSON list of item names with no recipe
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    restored_at = Column(DateTime, nullable=True)


# --- Platform-admin MFA (Receptionist Task 19; see app/mfa.py) -------------------

class AdminMfa(Base):
    """One TOTP authenticator per admin user. The secret is stored only
    encrypted (AES-256-GCM, bound to the user id). enabled_at is set when
    enrollment is confirmed with a valid code. last_used_step blocks replay
    of a code within its validity window. failed_attempts/locked_until
    throttle guessing durably, across processes."""
    __tablename__ = "admin_mfa"

    admin_user_id = Column(Integer, ForeignKey("admin_users.id", ondelete="CASCADE"), primary_key=True)
    secret_ciphertext = Column(String(500), nullable=False)
    enabled_at = Column(DateTime, nullable=True)
    last_used_step = Column(BigInteger, nullable=True)
    failed_attempts = Column(Integer, nullable=False, default=0, server_default="0")
    locked_until = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
    updated_at = Column(DateTime, default=datetime.utcnow, nullable=False)


class AdminMfaRecoveryCode(Base):
    """Single-use recovery codes, stored only as sha256 hashes."""
    __tablename__ = "admin_mfa_recovery_codes"
    __table_args__ = (UniqueConstraint("admin_user_id", "code_hash", name="uq_admin_mfa_recovery_user_code"),)

    id = Column(Integer, primary_key=True, index=True)
    admin_user_id = Column(Integer, ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False, index=True)
    code_hash = Column(String(64), nullable=False)
    used_at = Column(DateTime, nullable=True)
    created_at = Column(DateTime, default=datetime.utcnow, nullable=False)
