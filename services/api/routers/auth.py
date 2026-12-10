"""
Sign up, sign in, refresh, sign out.
"""

from typing import Annotated, Literal

from fastapi import APIRouter, Body, HTTPException, Query, Request, status
from fastapi.responses import RedirectResponse
from pydantic import BaseModel, EmailStr, Field

from services.api.dependencies import CurrentUserDep, DbDep
from shared.billing import features as plan_features
from shared.care import emergency
from shared.auth import google_oauth, otp, service
from shared.auth.passwords import (
    MAX_PASSWORD_LENGTH,
    MIN_PASSWORD_LENGTH,
    PasswordTooWeak,
)
from shared.auth.tokens import (
    TokenError,
    create_google_handoff,
    create_google_oauth_state,
    decode_google_handoff,
    decode_google_oauth_state,
)
from shared.config.settings import settings
from shared.db.models import Business, BusinessDNA, User
from shared import verticals
from shared.commands.tools import WRITE_ROLES
from shared.verticals import labels
from shared.team import settings as team_settings

router = APIRouter(prefix="/auth", tags=["auth"])


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    full_name: str | None = Field(default=None, max_length=255)
    business_name: str = Field(min_length=1, max_length=255)
    vertical: str = Field(default="general")


class LoginRequest(BaseModel):
    # An email address or a phone number. The field keeps its old name so existing clients still work.
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class TeamLoginRequest(BaseModel):
    team_id: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)


class ChangePasswordRequest(BaseModel):
    current_password: str = Field(min_length=1, max_length=MAX_PASSWORD_LENGTH)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


class SessionResponse(BaseModel):
    access_token: str
    refresh_token: str
    token_type: str = "bearer"
    user_id: str
    email: str | None
    business_id: str | None
    business_name: str | None
    vertical: str | None
    # True until a person signing in with a password someone else chose has set
    # their own; the app sends them to the change-password step first.
    must_change_password: bool = False


class MeResponse(BaseModel):
    user_id: str
    email: str | None
    # The Team ID, for people an owner added.
    team_id: str | None = None
    must_change_password: bool = False
    full_name: str | None
    # None until linked via /auth/account/phone/verify - see User.phone's
    # own docstring on why this is optional/additive rather than required.
    phone: str | None
    phone_verified: bool
    business_id: str | None
    business_name: str | None
    vertical: str | None
    # What this business actually has - e.g. "scheduling", "case_tracking" -
    # the one thing the frontend is allowed to gate a nav item or a page on.
    # Its vertical's declared list adjusted by the business's own overrides
    # (verticals.capabilities_for); the vertical is the default, not the
    # verdict. Never a second, frontend-side copy of the vertical->capability
    # map: that map already lives in shared/verticals/templates/*.json, and
    # duplicating it here is exactly the kind of drift the template system
    # exists to prevent.
    capabilities: list[str]
    autonomy: str | None
    role: str | None
    # What this business calls the parts of its queue, resolved across code
    # defaults, its vertical's template, and its own settings. Sent from here
    # because every page already fetches /auth/me, exactly like capabilities.
    queue_labels: dict
    # What the Knowledge page calls its Catalogue ("Courses" for an institution), resolved the same way.
    catalogue_labels: dict = {}
    # Settings.google_review_url made a first-class field on this response
    # rather than a raw settings passthrough - see UpdateMeRequest's own
    # reasoning for why this one key gets a named field instead of an
    # arbitrary-JSONB write endpoint.
    google_review_url: str | None
    # The business's own emergency desk number, said after 112 when a message is an emergency - only for a type
    # whose template has an emergency set (healthcare). shared/care/emergency.py.
    emergency_phone: str | None = None
    emergency_enabled: bool = False
    # The plan's key, and the features it leaves out (shared/billing/features.py) - the sidebar shows a lock.
    plan: str | None = None
    locked_features: list[str] = []
    # CUSTOMER_MEMORY_AI: false when the background reading of chats (promises, chat signals, customer summaries) is
    # off, so the apps hide what it would have filled.
    memory_ai: bool = True
    # Same reasoning, same pattern - the only way this business can ever
    # turn on shared/care/commitment_deadline_calls.py's proactive voice
    # calls, which previously had no UI path to enable at all.
    proactive_deadline_calls_enabled: bool
    # What this person may see and do (Team page -> "What agents can see"): see_money, take_payments,
    # see_phones, send_templates. Always all true for the owner and admins. The API enforces each one;
    # this is so the apps can hide what would only be refused.
    permissions: dict = Field(default_factory=dict)


def _session_response(s: service.Session) -> SessionResponse:
    return SessionResponse(
        access_token=s.access_token,
        refresh_token=s.refresh_token,
        user_id=str(s.user.id),
        email=s.user.email,
        business_id=str(s.business.id) if s.business else None,
        business_name=s.business.name if s.business else None,
        vertical=s.business.vertical if s.business else None,
        must_change_password=bool(s.user.must_change_password),
    )


@router.get("/verticals", tags=["auth"])
async def list_verticals() -> list[dict]:
    """The business types available at signup. Public - it precedes any account."""
    return verticals.available()


@router.post("/register", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
async def register(body: RegisterRequest, db: DbDep) -> SessionResponse:
    """
    Create an account and its first business.

    The vertical is chosen here, before anything else, because it seeds the
    business's DNA - prompts, flows, template set, dashboard defaults - so the
    agent is useful before a single conversation exists.
    """
    if body.vertical not in verticals.keys():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Unknown business type. Choose one of: "
                f"{', '.join(sorted(verticals.keys()))}"
            ),
        )

    try:
        session = await service.register(
            email=body.email,
            password=body.password,
            full_name=body.full_name,
            business_name=body.business_name,
            vertical=body.vertical,
            db=db,
        )
    except service.EmailAlreadyRegistered as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PasswordTooWeak as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)
        ) from exc

    return _session_response(session)


@router.post("/login", response_model=SessionResponse)
async def login(body: LoginRequest, db: DbDep) -> SessionResponse:
    try:
        session = await service.authenticate(body.email, body.password, db)
    except service.AccountLocked as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc),
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except service.AccountDisabled as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except service.InvalidCredentials as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc

    return _session_response(session)


@router.post("/team-login", response_model=SessionResponse)
async def team_login(body: TeamLoginRequest, db: DbDep) -> SessionResponse:
    """Sign in with the Team ID and password an owner or admin created."""
    try:
        session = await service.authenticate_team(body.team_id, body.password, db)
    except service.AccountLocked as exc:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc),
            headers={"Retry-After": str(exc.retry_after_seconds)},
        ) from exc
    except service.AccountDisabled as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except service.InvalidCredentials as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc
    return _session_response(session)


@router.post("/change-password", response_model=SessionResponse)
async def change_password(
    body: ChangePasswordRequest, current_user: CurrentUserDep, db: DbDep
) -> SessionResponse:
    """
    Choose your own password. Works while a handed-over password is still
    pending (the only thing such an account may do), and for anyone later.
    Signs every device out and returns a fresh session for this one.
    """
    try:
        session = await service.change_password(
            current_user.id, body.current_password, body.new_password, db
        )
    except service.WrongCurrentPassword as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except (PasswordTooWeak, service.AuthError) as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    return _session_response(session)


@router.post("/refresh", response_model=SessionResponse)
async def refresh(
    db: DbDep,
    refresh_token: Annotated[str, Body(embed=True)],
) -> SessionResponse:
    """
    Trade a refresh token for a new pair.

    The old token is consumed. Presenting a consumed one revokes every session
    for that user - a replayed token means it leaked.
    """
    try:
        session = await service.refresh_session(refresh_token, db)
    except service.InvalidCredentials as exc:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)
        ) from exc

    return _session_response(session)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT)
async def logout(
    db: DbDep,
    refresh_token: Annotated[str, Body(embed=True)],
) -> None:
    # Deliberately silent about whether the token existed. Signing out is not
    # a place to confirm whether a token is real.
    await service.revoke_session(refresh_token, db)


# ── Passwordless login/registration (shared/auth/otp.py) ──────────────────


def _otp_error(exc: otp.OtpError) -> HTTPException:
    return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


class OtpRequestIn(BaseModel):
    channel: Literal["email", "call"]
    destination: str


class OtpLoginIn(BaseModel):
    channel: Literal["email", "call"]
    destination: str
    code: str = Field(min_length=4, max_length=8)


class OtpRegisterIn(BaseModel):
    # Business Name, business type, full name and a password are always
    # required - the same four fields the plain /register form asks for.
    # What OTP adds on top is proof that the chosen email or phone number
    # is real and belongs to this person, before the account is created -
    # it is a verification gate, not a passwordless login mechanism, so
    # this account is signed into afterwards the same way /login works
    # (email+password), or with this same phone number read aloud again
    # next time (otp/login's "call" channel) if they chose phone.
    channel: Literal["email", "call"]
    destination: str
    code: str = Field(min_length=4, max_length=8)
    password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)
    full_name: str | None = Field(default=None, max_length=255)
    business_name: str = Field(min_length=1, max_length=255)
    vertical: str = Field(default="general")


@router.post("/otp/request", status_code=status.HTTP_204_NO_CONTENT)
async def otp_request(body: OtpRequestIn, db: DbDep) -> None:
    """
    Send a login/registration code. Works the same whether or not an
    account already exists at this destination - the frontend decides
    whether to call /otp/login or /otp/register next based on what the
    person is actually trying to do, same code either way.
    """
    try:
        await otp.request(body.destination, body.channel, db, purpose="login_or_register")
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc


@router.post("/otp/login", response_model=SessionResponse)
async def otp_login(body: OtpLoginIn, db: DbDep) -> SessionResponse:
    try:
        await otp.verify(body.destination, body.channel, body.code, db)
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc

    destination = otp.normalise_destination(body.destination, body.channel)
    try:
        session = await service.login_via_identifier(destination, body.channel, db)
    except service.UserNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.AccountDisabled as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc

    return _session_response(session)


@router.post("/otp/register", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
async def otp_register(body: OtpRegisterIn, db: DbDep) -> SessionResponse:
    """
    Create an account - business name, business type, full name and a
    real password, same as plain registration, plus proof (the code) that
    the chosen email or phone number actually belongs to this person.
    """
    if body.vertical not in verticals.keys():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown business type. Choose one of: {', '.join(sorted(verticals.keys()))}",
        )

    try:
        await otp.verify(body.destination, body.channel, body.code, db)
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc

    destination = otp.normalise_destination(body.destination, body.channel)
    try:
        if body.channel == "email":
            session = await service.register(
                email=destination, password=body.password, full_name=body.full_name,
                business_name=body.business_name, vertical=body.vertical, db=db,
            )
        else:
            session = await service.register_via_phone_otp(
                phone=destination, password=body.password, full_name=body.full_name,
                business_name=body.business_name, vertical=body.vertical, db=db,
            )
    except service.EmailAlreadyRegistered as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except service.PhoneAlreadyRegistered as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except PasswordTooWeak as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    return _session_response(session)


# ── Forgot password: prove the email or phone with a code, then choose a new password ──

class PasswordResetRequestIn(BaseModel):
    channel: Literal["email", "call"]
    destination: str = Field(min_length=3, max_length=320)


class PasswordResetConfirmIn(BaseModel):
    channel: Literal["email", "call"]
    destination: str = Field(min_length=3, max_length=320)
    code: str = Field(min_length=4, max_length=8)
    new_password: str = Field(min_length=MIN_PASSWORD_LENGTH, max_length=MAX_PASSWORD_LENGTH)


@router.post("/password-reset/request", status_code=status.HTTP_204_NO_CONTENT)
async def password_reset_request(body: PasswordResetRequestIn, db: DbDep) -> None:
    """
    Send a code to the email or phone number, if an active account is there. When there is none the person is
    told so ("No account found"): that is clearer for them than a code that never arrives, and no code or call
    is sent, so nothing is spent on a number that has no account.
    """
    try:
        destination = otp.normalise_destination(body.destination, body.channel)
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc
    user = await service.find_user_for_reset(destination, body.channel, db)
    if user is None:
        noun = "email address" if body.channel == "email" else "phone number"
        raise HTTPException(status.HTTP_404_NOT_FOUND, f"No account found with that {noun}.")
    if not user.is_active:
        raise HTTPException(status.HTTP_403_FORBIDDEN, "This account has been disabled.")
    try:
        await otp.request(destination, body.channel, db, purpose="password_reset")
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc


@router.post("/password-reset/confirm", status_code=status.HTTP_204_NO_CONTENT)
async def password_reset_confirm(body: PasswordResetConfirmIn, db: DbDep) -> None:
    try:
        await otp.verify(body.destination, body.channel, body.code, db)
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc
    destination = otp.normalise_destination(body.destination, body.channel)
    try:
        await service.reset_password(destination, body.channel, body.new_password, db)
    except service.UserNotFound as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except service.AccountDisabled as exc:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=str(exc)) from exc
    except PasswordTooWeak as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


class AddPhoneRequestIn(BaseModel):
    phone: str


class AddPhoneVerifyIn(BaseModel):
    phone: str
    code: str = Field(min_length=4, max_length=8)


@router.post("/account/phone/request", status_code=status.HTTP_204_NO_CONTENT)
async def account_phone_request(
    body: AddPhoneRequestIn, current_user: CurrentUserDep, db: DbDep,
) -> None:
    """
    Link a phone number to the signed-in account, so a future login can
    use it. Places a call that reads the code aloud - never SMS, see
    shared/auth/otp.py's own module docstring on why.
    """
    try:
        await otp.request(body.phone, "call", db, purpose="add_phone")
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc


@router.post("/account/phone/verify", response_model=MeResponse)
async def account_phone_verify(
    body: AddPhoneVerifyIn, current_user: CurrentUserDep, db: DbDep,
) -> MeResponse:
    try:
        await otp.verify(body.phone, "call", body.code, db)
    except otp.OtpError as exc:
        raise _otp_error(exc) from exc

    phone = otp.normalise_destination(body.phone, "call")
    try:
        await service.link_phone(current_user.id, phone, db)
    except service.AuthError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    return await me(current_user, db)


# ── Google sign-in/sign-up ───────────────────────────────────────────────────
# Three hops: /google/start hands back where to send the browser, Google
# redirects to /google/callback with no Krova session of its own, and that
# redirects the browser again to the frontend with a short-lived handoff code
# - never the real tokens - for /google/exchange to trade in. See
# shared/auth/tokens.py's own module comment for why the handoff exists
# rather than putting access/refresh tokens straight in a URL.

class GoogleStartUrl(BaseModel):
    authorize_url: str


def _google_redirect_uri() -> str:
    if not settings.public_base_url:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="PUBLIC_BASE_URL is not configured on this server",
        )
    return f"{settings.public_base_url.rstrip('/')}/api/v1/auth/google/callback"


@router.get("/google/start", response_model=GoogleStartUrl)
async def google_start(
    business_name: str | None = Query(default=None, max_length=255),
    vertical: str | None = Query(default=None),
    app: bool = Query(default=False),
) -> GoogleStartUrl:
    """
    Called from the login page (no params - existing account only) or the
    signup page (business_name/vertical from the form already on screen,
    carried through Google's own round trip in the state param - see
    create_google_oauth_state).
    """
    if vertical is not None and vertical not in verticals.keys():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Unknown business type",
        )
    return_to = settings.app_base_url if app else None
    state = create_google_oauth_state(business_name, vertical, return_to)
    return GoogleStartUrl(
        authorize_url=google_oauth.authorize_url(state, _google_redirect_uri())
    )


@router.get("/google/callback", include_in_schema=False)
async def google_callback(
    db: DbDep,
    code: str | None = None,
    state: str | None = None,
    error: str | None = None,
) -> RedirectResponse:
    frontend = settings.frontend_base_url.rstrip("/")

    if error or not code or not state:
        return RedirectResponse(f"{frontend}/login?error=google_denied")

    try:
        parsed_state = decode_google_oauth_state(state)
    except TokenError:
        return RedirectResponse(f"{frontend}/login?error=google_expired")

    if parsed_state.get("return_to") == settings.app_base_url:
        frontend = f"{settings.app_base_url.rstrip('/')}/app"

    try:
        tokens = await google_oauth.exchange_code(code, _google_redirect_uri())
        userinfo = await google_oauth.fetch_userinfo(tokens["access_token"])
    except google_oauth.GoogleOAuthError:
        return RedirectResponse(f"{frontend}/login?error=google_failed")

    email = userinfo.get("email")
    if not email or not userinfo.get("email_verified"):
        return RedirectResponse(f"{frontend}/login?error=google_unverified_email")

    full_name = userinfo.get("name")
    business_name = parsed_state["business_name"]
    vertical = parsed_state["vertical"]

    # Every branch below either returns before writing anything or reaches
    # the handoff at the end - nothing here needs a manual commit/rollback,
    # DbDep's own get_db() already commits on a normal return and rolls back
    # on a raised exception (shared/db/session.py).
    try:
        session = await service.login_via_google(email, full_name, db)
    except service.UserNotFound:
        if not business_name:
            return RedirectResponse(f"{frontend}/signup?error=google_no_account")
        try:
            session = await service.register_via_google(
                email=email,
                full_name=full_name,
                business_name=business_name,
                vertical=vertical or "general",
                db=db,
            )
        except service.EmailAlreadyRegistered:
            # Lost a race with a second tab, or the account was created by a
            # password signup between login_via_google's lookup and here -
            # either way, the account exists now, so fall through to it.
            # register()'s own EmailAlreadyRegistered check runs before it
            # writes anything, so there is nothing to undo before retrying.
            session = await service.login_via_google(email, full_name, db)
    except service.AccountDisabled:
        return RedirectResponse(f"{frontend}/login?error=account_disabled")

    handoff = create_google_handoff(session.user.id)
    return RedirectResponse(f"{frontend}/auth/google/complete?code={handoff}")


@router.post("/google/exchange", response_model=SessionResponse)
async def google_exchange(
    db: DbDep,
    code: Annotated[str, Body(embed=True)],
) -> SessionResponse:
    """The frontend's only call after the Google round trip - trades the
    short-lived handoff code from the callback redirect for a real session."""
    try:
        user_id = decode_google_handoff(code)
    except TokenError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    try:
        session = await service.resume_session(user_id, db)
    except service.InvalidCredentials as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=str(exc)) from exc

    return _session_response(session)


@router.get("/me", response_model=MeResponse)
async def me(current_user: CurrentUserDep, db: DbDep) -> MeResponse:
    """
    Everything the app shell needs to render as this person, in one call -
    identity, which business, and how much the agent may do without them -
    rather than a `UserProfile` the frontend assumed existed as its own
    endpoint but never did.
    """
    user = await db.get(User, current_user.id)
    business = (
        await db.get(Business, current_user.business_id)
        if current_user.business_id
        else None
    )
    return MeResponse(
        user_id=str(current_user.id),
        email=current_user.email,
        team_id=user.username if user else None,
        must_change_password=bool(user and user.must_change_password),
        full_name=user.full_name if user else None,
        phone=user.phone if user else None,
        phone_verified=bool(user and user.phone_verified_at),
        business_id=str(current_user.business_id) if current_user.business_id else None,
        business_name=business.name if business else None,
        vertical=business.vertical if business else None,
        capabilities=verticals.capabilities_for(business) if business else [],
        queue_labels=labels.queue_labels(business) if business else {},
        catalogue_labels=labels.catalogue_labels(business) if business else {},
        autonomy=business.autonomy if business else None,
        role=current_user.role,
        google_review_url=(business.settings or {}).get("google_review_url") if business else None,
        emergency_phone=(business.settings or {}).get("emergency_phone") if business else None,
        emergency_enabled=bool(emergency.phrases(business)) if business else False,
        plan=getattr(business, "plan", None) if business else None,
        locked_features=sorted(plan_features.locked_for(getattr(business, "plan", None))) if business else [],
        memory_ai=settings.customer_memory_ai,
        proactive_deadline_calls_enabled=bool(
            (business.settings or {}).get("proactive_deadline_calls_enabled")
        ) if business else False,
        permissions=team_settings.permissions(business, current_user.role),
    )


class UpdateMeRequest(BaseModel):
    full_name: str | None = Field(default=None, max_length=255)
    business_name: str | None = Field(default=None, min_length=1, max_length=255)
    vertical: str | None = None
    # A named field rather than a generic settings dict - keeps this
    # endpoint from becoming an arbitrary-JSONB write surface while still
    # reusing Business.settings as the actual storage (same JSONB bag
    # already used for e.g. settings["pipeline_stages"]).
    google_review_url: str | None = Field(default=None, max_length=2000)
    # "" clears it.
    emergency_phone: str | None = Field(default=None, max_length=30)
    proactive_deadline_calls_enabled: bool | None = None


@router.post("/me", response_model=MeResponse)
async def update_me(
    body: UpdateMeRequest, current_user: CurrentUserDep, db: DbDep
) -> MeResponse:
    """
    Onboarding and Settings both land here - a person's name is theirs, the
    business name and vertical belong to the business, so this writes to
    both rows behind one call rather than the caller having to know that.
    """
    if body.vertical is not None and body.vertical not in verticals.keys():
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unknown vertical: {body.vertical}",
        )

    user = await db.get(User, current_user.id)
    if user is not None and body.full_name is not None:
        user.full_name = body.full_name

    business = (
        await db.get(Business, current_user.business_id)
        if current_user.business_id
        else None
    )

    if business is not None:
        current_settings = business.settings or {}
        # Settings' Save sends the whole form, business fields included, so the
        # check is on what would actually CHANGE - otherwise a team member
        # fixing their own name would be refused for re-sending the business
        # name they did not touch.
        changes_business = (
            (body.business_name is not None and body.business_name != business.name)
            or (body.vertical is not None and body.vertical != business.vertical)
            or (
                body.google_review_url is not None
                and body.google_review_url != (current_settings.get("google_review_url") or "")
            )
            or (
                body.emergency_phone is not None
                and body.emergency_phone != (current_settings.get("emergency_phone") or "")
            )
            or (
                body.proactive_deadline_calls_enabled is not None
                and body.proactive_deadline_calls_enabled
                != bool(current_settings.get("proactive_deadline_calls_enabled"))
            )
        )
        if changes_business and current_user.role not in WRITE_ROLES:
            # A person's own name is theirs to change; the business's name,
            # type and settings are the owner's or an admin's - changing the
            # type switches whole modules and the AI's rules for everyone.
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only the owner or an admin can change the business's details.",
            )

    if business is not None:
        if body.business_name is not None:
            business.name = body.business_name
        if body.vertical is not None:
            verticals.apply_vertical_change(
                business, await db.get(BusinessDNA, business.id), body.vertical
            )
        if body.google_review_url is not None:
            business.settings = {**(business.settings or {}), "google_review_url": body.google_review_url}
        if body.emergency_phone is not None:
            number = emergency.clean_phone(body.emergency_phone)
            if body.emergency_phone.strip() and number is None:
                raise HTTPException(status_code=422, detail="The emergency number should be a phone number, like 98765 43210.")
            business.settings = {**(business.settings or {}), "emergency_phone": number}
        if body.proactive_deadline_calls_enabled is not None:
            business.settings = {
                **(business.settings or {}),
                "proactive_deadline_calls_enabled": body.proactive_deadline_calls_enabled,
            }

    await db.commit()

    return MeResponse(
        user_id=str(current_user.id),
        email=current_user.email,
        full_name=user.full_name if user else None,
        phone=user.phone if user else None,
        phone_verified=bool(user and user.phone_verified_at),
        business_id=str(current_user.business_id) if current_user.business_id else None,
        business_name=business.name if business else None,
        vertical=business.vertical if business else None,
        capabilities=verticals.capabilities_for(business) if business else [],
        queue_labels=labels.queue_labels(business) if business else {},
        catalogue_labels=labels.catalogue_labels(business) if business else {},
        autonomy=business.autonomy if business else None,
        role=current_user.role,
        google_review_url=(business.settings or {}).get("google_review_url") if business else None,
        emergency_phone=(business.settings or {}).get("emergency_phone") if business else None,
        emergency_enabled=bool(emergency.phrases(business)) if business else False,
        plan=getattr(business, "plan", None) if business else None,
        locked_features=sorted(plan_features.locked_for(getattr(business, "plan", None))) if business else [],
        memory_ai=settings.customer_memory_ai,
        proactive_deadline_calls_enabled=bool(
            (business.settings or {}).get("proactive_deadline_calls_enabled")
        ) if business else False,
        permissions=team_settings.permissions(business, current_user.role),
    )
