"""
Pydantic schemas define the shape of data going in and out of the API.
FastAPI uses these to validate requests and to auto-generate the
interactive API docs at /docs.
"""

import re
from datetime import date as date_type, datetime, time as time_type
from urllib.parse import urlparse

from pydantic import BaseModel, BeforeValidator, EmailStr, Field, computed_field, field_validator, model_validator
from typing import Annotated, List, Literal, Optional

from . import restaurant_time
from .plans import PlanCode
from .roles import ROLE_PERMISSIONS, RestaurantRole
from .subscriptions import SubscriptionStatus


CHAT_MESSAGE_MAX_LENGTH = 2000
CHAT_HISTORY_MAX_TURNS = 40


class ChatMessage(BaseModel):
    # Restricted to the two real conversation roles so a client can't
    # inject a history entry with, e.g., role="system" that gets passed
    # straight into the Gemini call in llm.py.
    role: Literal["user", "assistant"]
    content: str = Field(
        ...,
        max_length=CHAT_MESSAGE_MAX_LENGTH,
        description="A single past turn's text",
    )


class ChatRequest(BaseModel):
    message: str = Field(
        ...,
        min_length=1,
        max_length=CHAT_MESSAGE_MAX_LENGTH,
        description="The customer's message",
    )
    history: Optional[List[ChatMessage]] = Field(
        default=[],
        max_length=CHAT_HISTORY_MAX_TURNS,
        description="Previous turns in this conversation, oldest first. "
                     "Capped so a client can't force unbounded, costly "
                     "context into every Gemini call.",
    )
    restaurant_id: Optional[int] = Field(
        default=None,
        ge=1,
        description="Optional. The demo chat only ever serves the server-configured "
                    "demo restaurant (DEMO_CHAT_RESTAURANT_ID); naming any other "
                    "restaurant is answered with 404, exactly like a disabled demo.",
    )
    conversation_token: Optional[str] = Field(
        default=None,
        description="Opaque token from a previous X-Conversation-Token response "
                     "header, to resume that conversation's persisted history. "
                     "Omit to start a new conversation. Unknown or cross-restaurant "
                     "tokens are treated exactly like no token — a new conversation "
                     "starts silently, never an error.",
    )


class ChatResponse(BaseModel):
    reply: str


class RestaurantUpdate(BaseModel):
    name: Optional[str] = None
    address: Optional[str] = None
    phone: Optional[str] = None
    email: Optional[str] = None
    map_link: Optional[str] = None
    parking_notes: Optional[str] = None
    seating_capacity: Optional[int] = Field(default=None, ge=1)


class MenuItemCreate(BaseModel):
    category: str
    name: str
    description: Optional[str] = None
    price: float
    dietary_tags: Optional[str] = None


class MenuItemUpdate(BaseModel):
    category: Optional[str] = None
    name: Optional[str] = None
    description: Optional[str] = None
    price: Optional[float] = None
    dietary_tags: Optional[str] = None


class OpeningHoursUpdate(BaseModel):
    day_of_week: Optional[str] = None
    open_time: Optional[str] = None
    close_time: Optional[str] = None
    is_closed: Optional[bool] = None


# --- FAQs (Stage 3 Step 4: restaurant onboarding completeness) ---

FAQ_QUESTION_MAX_LENGTH = 500
FAQ_ANSWER_MAX_LENGTH = 2000


class FAQCreate(BaseModel):
    question: str = Field(..., min_length=1, max_length=FAQ_QUESTION_MAX_LENGTH)
    answer: str = Field(..., min_length=1, max_length=FAQ_ANSWER_MAX_LENGTH)


class FAQUpdate(BaseModel):
    question: Optional[str] = Field(default=None, min_length=1, max_length=FAQ_QUESTION_MAX_LENGTH)
    answer: Optional[str] = Field(default=None, min_length=1, max_length=FAQ_ANSWER_MAX_LENGTH)


# --- Opening-hours creation (Stage 3 Step 4) ---
# A newly onboarded restaurant has no OpeningHours rows at all (only
# PATCH-to-update existed before this stage). This lets one or all
# seven days be created through the same endpoint, with real HH:MM
# format validation — a gap that existed even in OpeningHoursUpdate
# above, which this deliberately does not retroactively change.

DayOfWeek = Literal[
    "Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"
]


class OpeningHoursCreateItem(BaseModel):
    day_of_week: DayOfWeek
    open_time: Optional[str] = Field(default=None, description="24-hour \"HH:MM\", e.g. \"12:00\"")
    close_time: Optional[str] = Field(default=None, description="24-hour \"HH:MM\", e.g. \"22:00\"")
    is_closed: bool = False

    @field_validator("open_time", "close_time")
    @classmethod
    def _validate_time_format(cls, v):
        if v is None:
            return v
        # Same "HH:MM" shape app/booking.py's _parse_hhmm() expects when
        # it later reads these values back out for availability checks —
        # validated here so bad input is rejected at creation (422)
        # instead of surfacing as an unhandled error during a booking.
        try:
            datetime.strptime(v, "%H:%M")
        except ValueError:
            raise ValueError('must be in 24-hour "HH:MM" format, e.g. "12:00"')
        return v

    @model_validator(mode="after")
    def _require_times_unless_closed(self):
        if not self.is_closed and (self.open_time is None or self.close_time is None):
            raise ValueError("open_time and close_time are required unless is_closed is true")
        return self


def _validate_no_duplicate_days_in_request(items: List[OpeningHoursCreateItem]) -> List[OpeningHoursCreateItem]:
    seen = set()
    for item in items:
        if item.day_of_week in seen:
            raise ValueError(f"Duplicate day_of_week in request: {item.day_of_week}")
        seen.add(item.day_of_week)
    return items


class OpeningHoursCreate(BaseModel):
    # A plain list would also work as the request body, but wrapping it
    # lets us validate cross-item constraints (no day repeated within
    # the same request) with a single model-level validator.
    days: List[OpeningHoursCreateItem] = Field(..., min_length=1, max_length=7)

    @field_validator("days")
    @classmethod
    def _check_no_duplicates(cls, v):
        return _validate_no_duplicate_days_in_request(v)


# --- Bookings ---

BOOKING_NAME_MAX_LENGTH = 200
BOOKING_CONTACT_MAX_LENGTH = 30
BOOKING_NOTES_MAX_LENGTH = 500
BOOKING_MAX_PARTY_SIZE = 20
# How far ahead a booking can be made — a deliberate cap, same rationale
# as the /chat input limits: bounds obviously-bogus input (e.g. a date
# decades out) rather than any real business constraint.
BOOKING_MAX_ADVANCE_DAYS = 365

BookingStatus = Literal["confirmed", "cancelled"]


def _validate_booking_date(value: Optional[date_type]) -> Optional[date_type]:
    if value is None:
        return value
    # UK restaurant date (Receptionist Task 6), not the server's UTC date —
    # the same calendar booking.py and the AI's context use.
    today = restaurant_time.today()
    if value < today:
        raise ValueError("booking_date cannot be in the past")
    if (value - today).days > BOOKING_MAX_ADVANCE_DAYS:
        raise ValueError(f"booking_date cannot be more than {BOOKING_MAX_ADVANCE_DAYS} days in the future")
    return value


class BookingCreate(BaseModel):
    customer_name: str = Field(..., min_length=1, max_length=BOOKING_NAME_MAX_LENGTH)
    phone: str = Field(..., min_length=1, max_length=BOOKING_CONTACT_MAX_LENGTH)
    email: EmailStr
    booking_date: date_type
    booking_time: time_type
    party_size: int = Field(..., ge=1, le=BOOKING_MAX_PARTY_SIZE)
    notes: Optional[str] = Field(default=None, max_length=BOOKING_NOTES_MAX_LENGTH)

    @field_validator("booking_date")
    @classmethod
    def _check_booking_date(cls, v):
        return _validate_booking_date(v)


class BookingUpdate(BaseModel):
    customer_name: Optional[str] = Field(default=None, min_length=1, max_length=BOOKING_NAME_MAX_LENGTH)
    phone: Optional[str] = Field(default=None, min_length=1, max_length=BOOKING_CONTACT_MAX_LENGTH)
    email: Optional[EmailStr] = None
    booking_date: Optional[date_type] = None
    booking_time: Optional[time_type] = None
    party_size: Optional[int] = Field(default=None, ge=1, le=BOOKING_MAX_PARTY_SIZE)
    status: Optional[BookingStatus] = None
    notes: Optional[str] = Field(default=None, max_length=BOOKING_NOTES_MAX_LENGTH)

    @field_validator("booking_date")
    @classmethod
    def _check_booking_date(cls, v):
        return _validate_booking_date(v)


class BookingOut(BaseModel):
    id: int
    restaurant_id: int
    customer_name: str
    phone: str
    email: str
    booking_date: date_type
    booking_time: time_type
    party_size: int
    status: str
    notes: Optional[str] = None

    model_config = {"from_attributes": True}


# --- Platform admin (Stage 3 Step 3: multi-tenant authorization) ---
# Superadmin-only endpoints for onboarding restaurants and issuing/
# managing restaurant-scoped admin keys. See app/routers/platform_admin.py.

class RestaurantCreate(BaseModel):
    name: str = Field(..., min_length=1)
    address: str = Field(..., min_length=1)
    phone: str = Field(..., min_length=1)
    email: EmailStr
    map_link: Optional[str] = None
    parking_notes: Optional[str] = None
    seating_capacity: int = Field(default=40, ge=1)


class AdminUserCreate(BaseModel):
    label: str = Field(..., min_length=1, max_length=200)
    restaurant_ids: List[int] = Field(..., min_length=1)
    # Phase 1 RBAC: the role granted at every listed restaurant. Only the
    # platform superadmin can call this endpoint, so only they can
    # assign roles. Defaults to "owner" (the pre-Phase-1 behaviour).
    role: RestaurantRole = "owner"


class RestaurantAccessOut(BaseModel):
    restaurant_id: int
    role: str

    # Receptionist Task 17: what this role may do here, derived from the role
    # by app/roles.py wherever a grant is returned (login, /admin/me, admin
    # users), so the dashboard shows exactly the controls the API allows.
    @computed_field
    @property
    def permissions(self) -> List[str]:
        return sorted(ROLE_PERMISSIONS.get(self.role, ()))


class RestaurantAccessGrant(BaseModel):
    role: RestaurantRole


class AdminUserOut(BaseModel):
    id: int
    label: str
    is_active: bool
    created_at: datetime
    restaurant_ids: List[int]
    email: Optional[str] = None
    restaurant_access: List[RestaurantAccessOut] = []

    model_config = {"from_attributes": True}


class AdminUserCreateOut(AdminUserOut):
    # The plaintext key is only ever present in this creation/rotation
    # response — it is never retrievable again afterwards (only its
    # hash is stored; see app/admin_keys.py).
    api_key: str


class AdminUserUpdate(BaseModel):
    is_active: Optional[bool] = None
    label: Optional[str] = Field(default=None, min_length=1, max_length=200)


# --- Admin identity (Stage 3 Step 6A: dashboard) ---

class AdminMeOut(BaseModel):
    is_superadmin: bool
    # None means "every restaurant" (superadmin, or support admin with
    # read-only access). For a scoped admin, the exact set
    # require_restaurant_access already enforces.
    restaurant_ids: Optional[List[int]] = None
    # Phase 1 additions (additive; existing clients ignore them).
    restaurant_access: List[RestaurantAccessOut] = []
    platform_role: Optional[str] = None
    # Platform support: the read-only permissions it holds on every
    # restaurant. None for superadmin (everything) and restaurant users.
    platform_permissions: Optional[List[str]] = None
    auth_method: Optional[str] = None
    email: Optional[str] = None
    # Receptionist Task 19: signed in with a password but MFA still to do.
    mfa_pending: bool = False


class AuditEventOut(BaseModel):
    id: int
    action: str
    actor_type: str
    actor_admin_user_id: Optional[int] = None
    restaurant_id: Optional[int] = None
    details: Optional[str] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class RestaurantOut(BaseModel):
    id: int
    name: str
    address: str
    phone: str
    email: str
    map_link: Optional[str] = None
    parking_notes: Optional[str] = None
    seating_capacity: int

    model_config = {"from_attributes": True}


class RestaurantWithSubscriptionOut(RestaurantOut):
    """
    RestaurantOut plus two additive fields (Jantar SaaS Phase 2) for the
    superadmin restaurant list — GET /admin/platform/restaurants. Both
    are None only for a restaurant onboarded in the gap between the
    Phase 1 migration and this deploy (not expected going forward — see
    routers/platform_admin.py:create_restaurant).
    """
    plan_code: Optional[str] = None
    subscription_status: Optional[str] = None


# --- Subscriptions (Jantar SaaS Phase 2 — visibility only; no
# payment provider, checkout, or usage enforcement yet) ---

class PlanDetailsOut(BaseModel):
    monthly_price_usd: int
    max_conversations_per_month: int
    max_admin_users: int
    whatsapp_enabled: bool
    custom_widget_branding: str


class SubscriptionUsageOut(BaseModel):
    conversations_this_period: int


class SubscriptionOut(BaseModel):
    """Restaurant-scoped view — GET /admin/restaurant/{id}/subscription.
    Deliberately excludes provider-linked fields (billing_provider,
    provider_customer_id, provider_subscription_id): those are an
    internal/superadmin-only detail, not something a restaurant admin
    needs to see."""
    restaurant_id: int
    plan_code: str
    plan_name: str
    status: str
    current_period_end: Optional[datetime] = None
    cancel_at_period_end: bool
    usage: SubscriptionUsageOut
    limits: PlanDetailsOut


class SubscriptionAdminOut(BaseModel):
    """Superadmin view — GET/PATCH .../platform/restaurants/{id}/subscription.
    The full raw row, including provider-linked fields, for internal
    visibility/debugging."""
    id: int
    restaurant_id: int
    plan_code: str
    status: str
    billing_provider: Optional[str] = None
    provider_customer_id: Optional[str] = None
    provider_subscription_id: Optional[str] = None
    provider_price_id: Optional[str] = None
    current_period_end: Optional[datetime] = None
    cancel_at_period_end: bool
    created_at: datetime
    updated_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class SubscriptionAdminUpdate(BaseModel):
    """
    Manual plan/status changes only (Jantar SaaS Phase 2) — the only
    fields a superadmin may edit while no payment provider is wired.
    Provider-linked fields are intentionally not exposed here; see
    routers/platform_admin.py:update_restaurant_subscription.
    """
    plan_code: Optional[PlanCode] = None
    status: Optional[SubscriptionStatus] = None


class CheckoutSessionOut(BaseModel):
    """
    Response for POST /admin/restaurant/{id}/checkout-session (Jantar
    SaaS Phase 4.1). checkout_token is opaque to the frontend — it only
    ever passes it straight through to Paddle as
    customData.checkout_token (see frontend/admin.html); it never
    decodes or inspects it. Deliberately exposes nothing else: not the
    signing secret, not a raw restaurant_id, not any Subscription data.

    price_ids / paddle_environment (staging configuration): the public,
    non-secret Paddle price ids for this backend's Paddle environment,
    so the dashboard never hard-codes live prices, and refuses to open a
    checkout whose environment differs from the page's own.
    """
    checkout_token: str
    price_ids: dict[str, str]
    paddle_environment: str


# --- WhatsApp number mapping (Stage 3 Step 6B) ---
# Superadmin-only, platform-admin management of the one-per-restaurant
# WhatsApp phone_number_id mapping — see app/models.py:WhatsAppNumber.

class WhatsAppNumberCreate(BaseModel):
    phone_number_id: str = Field(..., min_length=1)
    display_phone_number: str = Field(..., min_length=1)


class WhatsAppNumberOut(BaseModel):
    id: int
    restaurant_id: int
    phone_number_id: str
    display_phone_number: str
    created_at: datetime

    model_config = {"from_attributes": True}


# --- Widget config (Stage 4 Phase A: Production Customer Widget) ---
# Restaurant-scoped admin management of the one-per-restaurant public
# widget branding/config — see app/models.py:WidgetConfig. widget_key
# itself is never client-suppliable; it's generated server-side (see
# app/widget_keys.py) and only ever returned, never accepted as input.

WIDGET_WELCOME_MESSAGE_MAX_LENGTH = 500
WIDGET_LANGUAGE_MAX_LENGTH = 20
WIDGET_LOGO_URL_MAX_LENGTH = 2000

# Exactly "#" + 6 hex digits (e.g. "#7a2e2e") — no 3-digit shorthand, no
# named colors, nothing a browser would need to further interpret.
_HEX_COLOR_PATTERN = re.compile(r"^#[0-9A-Fa-f]{6}$")


class WidgetConfigUpdate(BaseModel):
    """
    Used for both creating and updating a restaurant's widget config
    (the POST endpoint upserts — see app/routers/admin.py) — every field
    is optional so a partial update only touches what's provided
    (exclude_unset=True at the call site), matching this project's
    existing RestaurantUpdate/AdminUserUpdate convention.
    """
    welcome_message: Optional[str] = Field(default=None, max_length=WIDGET_WELCOME_MESSAGE_MAX_LENGTH)
    primary_language: Optional[str] = Field(default=None, min_length=1, max_length=WIDGET_LANGUAGE_MAX_LENGTH)
    logo_url: Optional[str] = Field(default=None, max_length=WIDGET_LOGO_URL_MAX_LENGTH)
    accent_color: Optional[str] = None
    booking_enabled: Optional[bool] = None
    ordering_enabled: Optional[bool] = None   # Receptionist Task 12
    is_active: Optional[bool] = None

    @field_validator("welcome_message", "primary_language", "logo_url")
    @classmethod
    def _blank_becomes_none(cls, v):
        # An empty string means "clear this field" rather than "set it to
        # the empty string" — treated as None so it falls back to the
        # model's default/blank display, not a visibly-empty value.
        if v is not None and v.strip() == "":
            return None
        return v

    @field_validator("logo_url")
    @classmethod
    def _validate_logo_url(cls, v):
        if v is None:
            return None
        parsed = urlparse(v)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError('logo_url must be an absolute http(s) URL, e.g. "https://example.com/logo.png"')
        return v

    @field_validator("accent_color")
    @classmethod
    def _validate_accent_color(cls, v):
        if v is None:
            return None
        if not _HEX_COLOR_PATTERN.match(v):
            raise ValueError('accent_color must be a 6-digit hex color, e.g. "#7a2e2e"')
        return v


def _validate_exact_origin(v: str) -> str:
    """
    Enforces exactly "scheme://host[:port]" — the literal shape a
    browser's Origin header always takes (no path, query, fragment, or
    trailing slash) — and normalizes scheme/host to lowercase for
    case-insensitive comparison (browsers always send lowercase anyway;
    this is purely defensive). No wildcard subdomains in v1: this
    accepts one exact origin per call, never a pattern.
    """
    parsed = urlparse(v.strip())
    if parsed.scheme not in ("http", "https"):
        raise ValueError('origin must start with "http://" or "https://"')
    if not parsed.hostname:
        raise ValueError("origin must include a host")
    if "*" in parsed.hostname:
        raise ValueError("origin must not contain a wildcard — register each exact host separately")
    if parsed.path or parsed.params or parsed.query or parsed.fragment:
        raise ValueError(
            'origin must be exactly "scheme://host[:port]" — no path, query, '
            "fragment, or trailing slash"
        )
    normalized = f"{parsed.scheme.lower()}://{parsed.hostname.lower()}"
    if parsed.port:
        normalized += f":{parsed.port}"
    return normalized


WIDGET_ORIGIN_MAX_LENGTH = 255


class WidgetAllowedOriginCreate(BaseModel):
    origin: str = Field(..., min_length=1, max_length=WIDGET_ORIGIN_MAX_LENGTH)

    @field_validator("origin")
    @classmethod
    def _check_origin(cls, v):
        return _validate_exact_origin(v)


class WidgetAllowedOriginOut(BaseModel):
    id: int
    origin: str
    created_at: datetime

    model_config = {"from_attributes": True}


class WidgetConfigOut(BaseModel):
    id: int
    restaurant_id: int
    widget_key: str
    welcome_message: Optional[str] = None
    primary_language: str
    logo_url: Optional[str] = None
    accent_color: Optional[str] = None
    booking_enabled: bool
    ordering_enabled: bool = False   # Receptionist Task 12
    is_active: bool
    created_at: datetime
    allowed_origins: List[WidgetAllowedOriginOut] = []

    model_config = {"from_attributes": True}


# --- Public widget config (Stage 4 Phase B) ---
# Unlike WidgetConfigOut above (an authenticated admin view), this is
# the shape returned by the PUBLIC, unauthenticated
# GET /widget/{widget_key}/config (see app/routers/widget.py). It is
# deliberately NOT built via model_config={"from_attributes": True}
# passthrough of the WidgetConfig ORM row — every field here is set by
# hand at the call site, so a future column added to WidgetConfig or
# Restaurant can never leak through this endpoint just because the ORM
# object gained a new attribute. restaurant_id, WidgetConfig.id,
# is_active, and created_at are deliberately never included — none of
# them are public-safe or useful to an unauthenticated caller.

class WidgetPublicConfigOut(BaseModel):
    widget_key: str
    restaurant_name: str
    welcome_message: str
    primary_language: str
    logo_url: Optional[str] = None
    accent_color: Optional[str] = None
    booking_enabled: bool


# --- Public widget chat (Stage 4 Phase C) ---
# Deliberately minimal: no restaurant_id (tenant is resolved entirely
# server-side from the widget_key in the URL — see
# app/routers/widget.py), no history (a brand-new conversation always
# starts empty; there is no legacy client to stay compatible with here,
# unlike ChatRequest), and no conversation_token field — that's read
# from the X-Conversation-Token request header instead, so it never
# needs to appear in this body at all.

class WidgetChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=CHAT_MESSAGE_MAX_LENGTH)


# --- Conversations (Stage 3 Step 5: persistence) ---
# Read-only admin views. public_token is deliberately never included —
# it's the anonymous-customer-facing handle, not something an admin
# (who already has the integer id) needs or should be able to read back.

class ConversationOut(BaseModel):
    id: int
    restaurant_id: int
    channel: str
    created_at: datetime
    updated_at: datetime
    # Receptionist Task 4 — staff handoff (see app/staff_handoff.py).
    needs_attention: bool = False
    handoff_reason: Optional[str] = None
    handoff_summary: Optional[str] = None
    handoff_requested_at: Optional[datetime] = None
    handoff_email_status: Optional[str] = None
    handoff_resolved_at: Optional[datetime] = None

    model_config = {"from_attributes": True}


class MessageOut(BaseModel):
    id: int
    conversation_id: int
    role: str
    content: str
    triggered_tool_call: bool
    created_at: datetime


# --- Superadmin onboarding readiness checklist ---
# Read-only, computed entirely from existing tables/config (see
# app/onboarding_status.py) -- no new business rules enforced, no new
# table. `blocking` says whether this check counts toward
# RestaurantOnboardingStatusOut.overall_status; a non-blocking check is
# shown for visibility only and never prevents "ready".

class OnboardingCheckOut(BaseModel):
    key: str
    label: str
    status: Literal["complete", "needs_setup", "optional_not_configured"]
    blocking: bool
    detail: str
    next_actions: List[str] = []


class RestaurantOnboardingStatusOut(BaseModel):
    restaurant_id: int
    restaurant_name: str
    overall_status: Literal["ready", "incomplete", "critical_setup_missing"]
    checks: List[OnboardingCheckOut]

    model_config = {"from_attributes": True}

# --- Phase 1: self-service signup, activation, login ---
# Every token field is a body field (never a query parameter), so a token
# never appears in a URL, a request line, or an access log.

TokenStr = Annotated[str, Field(min_length=1, max_length=300)]


class SignupCreate(BaseModel):
    restaurant_name: str = Field(..., min_length=1, max_length=200)
    # The owner's private sign-in email. Never used as public restaurant
    # information (review fix M4).
    owner_email: EmailStr
    plan_code: PlanCode
    phone: Optional[str] = Field(default=None, max_length=50)
    address: Optional[str] = Field(default=None, max_length=300)
    # Optional PUBLIC contact address shown to customers (e.g. in AI chat).
    contact_email: Optional[EmailStr] = None
    # Anti-abuse (review fix M3): a hidden form field real users never fill
    # in, and the Cloudflare Turnstile response when CAPTCHA is configured.
    website: Optional[str] = Field(default=None, max_length=200)
    captcha_token: Optional[str] = Field(default=None, max_length=4096)


class GenericMessageOut(BaseModel):
    message: str


class TokenSubmit(BaseModel):
    token: TokenStr


class EmailOnlyRequest(BaseModel):
    email: EmailStr


class PlanOptionOut(BaseModel):
    plan_code: PlanCode
    display_name: str
    monthly_price_usd: int


class VerifyEmailConfirmOut(BaseModel):
    restaurant_id: int
    restaurant_name: str
    selected_plan_code: str
    plans: List[PlanOptionOut]
    # Authorizes only POST /signup/{restaurant_id}/start-checkout for this
    # one pending restaurant, for 24 hours. Kept by the page in memory /
    # sessionStorage — never in a URL.
    continuation_token: str
    # Passed to Paddle as custom_data.signup_reference on every checkout
    # for this signup. Not a credential for anything else: it can only
    # link a Paddle payment to THIS still-unpaid pending restaurant.
    checkout_reference: str


class TokenValidityOut(BaseModel):
    valid: bool


class StartCheckoutRequest(BaseModel):
    continuation_token: TokenStr
    plan_code: PlanCode
    # The Paddle environment the page will open the checkout in (Batch 1,
    # S1). When it differs from this backend's, the request is refused
    # BEFORE anything is recorded or a checkout token is issued. Optional
    # only for backward compatibility with an already-loaded older page.
    paddle_environment: Optional[Literal["production", "sandbox"]] = None


class StartCheckoutOut(BaseModel):
    checkout_token: str
    price_id: str
    plan_code: PlanCode
    customer_email: str
    # "production" or "sandbox": the page refuses to open a checkout if
    # its own Paddle environment differs (staging configuration).
    paddle_environment: str


class ActivationPreviewOut(BaseModel):
    restaurant_name: str
    email: str
    # True when this email already has a Jantar AI login: activation then
    # requires that account's EXISTING password and links the new
    # restaurant to it, instead of creating a second account.
    existing_account: bool


class ActivateRequest(BaseModel):
    token: TokenStr
    password: str = Field(..., min_length=1, max_length=1024)
    password_confirm: Optional[str] = Field(default=None, max_length=1024)


class AuthSessionOut(BaseModel):
    # Returned in the body because the __Host-csrf_token cookie is
    # host-only to the API host — page JavaScript on the frontend's own
    # origin cannot read it. Only an allowed origin can read this body
    # (credentialed CORS, app/auth_cors.py).
    csrf_token: str
    restaurant_ids: List[int]
    restaurant_access: List[RestaurantAccessOut]
    platform_role: Optional[str] = None
    # Receptionist Task 19: "not_required" (restaurant users), "verify" or
    # "enroll" (a platform admin who must complete MFA before this session
    # carries any privilege), or "verified".
    mfa: Literal["not_required", "verify", "enroll", "verified"] = "not_required"


class ActivateOut(AuthSessionOut):
    restaurant_id: int
    linked_existing_account: bool


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(..., min_length=1, max_length=1024)
    # Cloudflare Turnstile token (Hardening Batch 2, B2-1): only consulted
    # when the shared per-IP failure limit has been reached.
    captcha_token: Optional[str] = Field(default=None, max_length=4096)


class PasswordResetConfirm(BaseModel):
    token: TokenStr
    new_password: str = Field(..., min_length=1, max_length=1024)


class CsrfTokenOut(BaseModel):
    csrf_token: str


# --- Session lifecycle (Hardening Batch 2, B2-6) ---

class PasswordChangeRequest(BaseModel):
    current_password: str = Field(..., min_length=1, max_length=1024)
    new_password: str = Field(..., min_length=1, max_length=1024)


class SessionOut(BaseModel):
    """One of the caller's OWN active sessions. Never includes the session
    id or any secret/hash — only the numeric row id used to revoke it."""
    id: int
    created_at: Optional[datetime] = None
    last_seen_at: Optional[datetime] = None
    expires_at: datetime
    user_agent: Optional[str] = None
    current: bool


class SessionListOut(BaseModel):
    sessions: List[SessionOut]


class PendingSignupAdminOut(BaseModel):
    id: int
    restaurant_id: int
    owner_email: str
    email_verified_at: Optional[datetime] = None
    activated_at: Optional[datetime] = None
    activation_status: str
    activation_attempts: int
    activation_outcome_uncertain: bool
    activation_last_error: Optional[str] = None
    activation_queued_at: Optional[datetime] = None
    activation_first_attempted_at: Optional[datetime] = None
    activation_last_attempted_at: Optional[datetime] = None
    next_attempt_at: Optional[datetime] = None
    activation_expires_at: Optional[datetime] = None
    checkout_started_at: Optional[datetime] = None
    created_at: datetime

    model_config = {"from_attributes": True}


class ActivationResendOut(BaseModel):
    outcome: str


class PaddleEventAdminOut(BaseModel):
    """A recorded Paddle notification, without its raw payload (which can
    carry customer details). indicated_restaurant_id is the restaurant the
    event's OWN signed custom_data points at, if any."""
    id: int
    event_id: str
    event_type: str
    occurred_at: Optional[datetime] = None
    provider_subscription_id: Optional[str] = None
    restaurant_id: Optional[int] = None
    applied: bool
    created_at: datetime
    indicated_restaurant_id: Optional[int] = None


class PaddleEventReconcileOut(BaseModel):
    outcome: str
    restaurant_id: Optional[int] = None
    new_status: Optional[str] = None


class SignupConfigOut(BaseModel):
    # Public Turnstile site key when CAPTCHA is enabled, else null.
    turnstile_site_key: Optional[str] = None


# --- Kitchen orders (Receptionist Task 12; see app/orders.py) ---

class OrderItemOut(BaseModel):
    name: str
    quantity: int
    unit_price: float
    instructions: Optional[str] = None
    model_config = {"from_attributes": True}


class OrderStatusEventOut(BaseModel):
    from_status: Optional[str] = None
    to_status: str
    actor_type: str
    created_at: datetime
    customer_notified_at: Optional[datetime] = None
    model_config = {"from_attributes": True}


class OrderOut(BaseModel):
    id: int
    restaurant_id: int
    channel: str
    status: str
    customer_name: str
    phone: str
    email: Optional[str] = None
    notes: Optional[str] = None
    estimated_total: float
    created_at: datetime
    updated_at: datetime
    items: List[OrderItemOut]
    events: List[OrderStatusEventOut]
    allowed_next: List[str] = []
    model_config = {"from_attributes": True}


OrderStatus = Literal["new", "accepted", "preparing", "ready", "completed", "cancelled"]


class OrderStatusChange(BaseModel):
    to_status: OrderStatus
    expected_status: OrderStatus


# --- Customer support cases (Receptionist Task 13; see app/support.py) ---

SupportStatus = Literal["new", "open", "in_progress", "waiting_for_customer", "resolved", "closed"]
SupportPriority = Literal["low", "normal", "high", "urgent"]


class SupportCaseSummaryOut(BaseModel):
    id: int
    reference: str
    restaurant_id: int
    channel: str
    status: str
    priority: str
    category: str
    subject: str
    customer_name: Optional[str] = None
    customer_phone: Optional[str] = None
    customer_email: Optional[str] = None
    assigned_admin_user_id: Optional[int] = None
    assigned_label: Optional[str] = None
    version: int
    created_at: datetime
    updated_at: datetime
    resolved_at: Optional[datetime] = None
    closed_at: Optional[datetime] = None


class SupportMessageOut(BaseModel):
    id: int
    kind: str
    body: str
    author_label: Optional[str] = None
    created_at: datetime
    delivery_status: Optional[str] = None
    delivery_channel: Optional[str] = None
    delivered_at: Optional[datetime] = None


class SupportEventOut(BaseModel):
    event_type: str
    from_value: Optional[str] = None
    to_value: Optional[str] = None
    actor_type: str
    actor_label: Optional[str] = None
    created_at: datetime


class SupportTranscriptLine(BaseModel):
    role: str
    content: str
    created_at: datetime


class SupportCaseDetailOut(SupportCaseSummaryOut):
    initial_message: Optional[str] = None
    conversation_id: Optional[int] = None
    messages: List[SupportMessageOut] = []
    events: List[SupportEventOut] = []
    transcript: List[SupportTranscriptLine] = []
    allowed_next: List[str] = []
    whatsapp_window_open: Optional[bool] = None


class SupportStaffOut(BaseModel):
    id: int
    label: str


class SupportStatusChange(BaseModel):
    to_status: SupportStatus
    expected_version: int


class SupportAssign(BaseModel):
    admin_user_id: Optional[int] = None
    expected_version: int


class SupportPriorityChange(BaseModel):
    priority: SupportPriority
    expected_version: int


class SupportMessageIn(BaseModel):
    kind: Literal["staff_reply", "internal_note"]
    body: str = Field(..., min_length=1, max_length=4000)


# --- Inventory (Receptionist Task 14) ------------------------------------------------
# Quantities travel as decimal STRINGS ("2.5") so they are exact; numbers
# sent by a client are accepted and turned into strings before validation.

def _number_to_str(value):
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)):
        return repr(value) if isinstance(value, float) else str(value)
    return value


Quantity = Annotated[str, BeforeValidator(_number_to_str), Field(min_length=1, max_length=40)]
# Optional OUTSIDE the length constraint, so an explicit null is accepted.
OptionalQuantity = Optional[Annotated[str, BeforeValidator(_number_to_str), Field(max_length=40)]]
OptionalCost = Optional[Annotated[str, BeforeValidator(_number_to_str), Field(max_length=20)]]


class InventoryItemOut(BaseModel):
    id: int
    name: str
    category: str
    sku: Optional[str] = None
    unit: str
    unit_label: str
    quantity: str
    min_threshold: str
    max_threshold: Optional[str] = None
    cost_per_unit: Optional[float] = None
    supplier_name: Optional[str] = None
    supplier_contact: Optional[str] = None
    is_active: bool
    level: Optional[str] = None            # None | "low" | "out"
    version: int
    created_at: datetime
    updated_at: datetime


class InventoryItemCreate(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    category: str = Field(min_length=1, max_length=100)
    sku: Optional[str] = Field(default=None, max_length=64)
    unit: str = Field(min_length=1, max_length=20)
    opening_quantity: OptionalQuantity = None
    min_threshold: OptionalQuantity = None
    max_threshold: OptionalQuantity = None
    cost_per_unit: OptionalCost = None
    supplier_name: Optional[str] = Field(default=None, max_length=200)
    supplier_contact: Optional[str] = Field(default=None, max_length=320)


class InventoryItemUpdate(BaseModel):
    expected_version: int
    name: Optional[str] = Field(default=None, max_length=200)
    category: Optional[str] = Field(default=None, max_length=100)
    sku: Optional[str] = Field(default=None, max_length=64)
    unit: Optional[str] = Field(default=None, max_length=20)
    min_threshold: OptionalQuantity = None
    max_threshold: OptionalQuantity = None
    cost_per_unit: OptionalCost = None
    supplier_name: Optional[str] = Field(default=None, max_length=200)
    supplier_contact: Optional[str] = Field(default=None, max_length=320)
    is_active: Optional[bool] = None


class StockMovementIn(BaseModel):
    movement_type: Literal["received", "wastage", "adjustment", "correction"]
    quantity: Quantity
    unit: Optional[str] = Field(default=None, max_length=20)
    reason: Optional[str] = Field(default=None, max_length=500)
    purchase_reference: Optional[str] = Field(default=None, max_length=100)
    expected_version: Optional[int] = None
    from_assistant: bool = False            # recorded in the audit log only


class StockReversalIn(BaseModel):
    reason: str = Field(min_length=1, max_length=500)


class StockMovementOut(BaseModel):
    id: int
    inventory_item_id: int
    item_name: str
    unit_label: str
    movement_type: str
    movement_label: str
    change: str                              # signed, in the item's unit, e.g. "-0.25"
    entered_quantity: str
    entered_unit: str
    balance_after: str
    reason: Optional[str] = None
    order_id: Optional[int] = None
    purchase_reference: Optional[str] = None
    reverses_movement_id: Optional[int] = None
    reversed_by_movement_id: Optional[int] = None
    actor_label: str
    created_at: datetime


class RecipeLineIn(BaseModel):
    inventory_item_id: int
    quantity: Quantity
    unit: Optional[str] = Field(default=None, max_length=20)


class RecipeIn(BaseModel):
    ingredients: List[RecipeLineIn] = Field(default_factory=list, max_length=30)


class RecipeLineOut(BaseModel):
    inventory_item_id: int
    item_name: str
    quantity: str
    unit: str
    per_portion_in_item_unit: str
    item_unit: str


class MenuStockOut(BaseModel):
    menu_item_id: int
    name: str
    category: str
    availability: str                         # staff setting: available | sold_out
    effective: str                            # available | sold_out | uncertain
    reason: Optional[str] = None
    portions_in_stock: Optional[int] = None   # None = no recipe (stock use unknown)
    recipe: List[RecipeLineOut]


class MenuAvailabilityIn(BaseModel):
    availability: Literal["available", "sold_out"]


class InventorySummaryOut(BaseModel):
    active_items: int
    low: int
    out: int
    can_view: bool
    can_record_stock: bool
    can_manage: bool


class OrderDeductionOut(BaseModel):
    order_id: int
    status: str
    unmapped_items: List[str]
    created_at: datetime
    restored_at: Optional[datetime] = None


class InventoryAssistantIn(BaseModel):
    question: str = Field(min_length=1, max_length=1000)


class InventoryProposalOut(BaseModel):
    inventory_item_id: int
    item_name: str
    movement_type: str
    quantity: str
    unit: str
    reason: Optional[str] = None
    purchase_reference: Optional[str] = None
    expected_version: int


class InventoryAssistantOut(BaseModel):
    reply: str
    proposals: List[InventoryProposalOut]


# --- Platform-admin MFA (Receptionist Task 19) ------------------------------------

class MfaStatusOut(BaseModel):
    required: bool
    enrolled: bool
    verified: bool
    recovery_codes_remaining: Optional[int] = None


class MfaEnrollStartOut(BaseModel):
    secret: str
    otpauth_uri: str


class MfaCodeIn(BaseModel):
    code: str = Field(min_length=6, max_length=12)


class MfaVerifyIn(BaseModel):
    code: Optional[str] = Field(default=None, min_length=6, max_length=12)
    recovery_code: Optional[str] = Field(default=None, min_length=8, max_length=40)

    @model_validator(mode="after")
    def _exactly_one(self):
        if bool(self.code) == bool(self.recovery_code):
            raise ValueError("Give either an authenticator code or a recovery code.")
        return self


class MfaRecoveryCodesOut(BaseModel):
    recovery_codes: List[str]


class MfaEnrolledOut(AuthSessionOut):
    recovery_codes: List[str]
