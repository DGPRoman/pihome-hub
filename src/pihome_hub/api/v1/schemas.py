"""Request and response bodies for the v1 API."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

from pihome_hub.accounts import MAX_PASSWORD_LENGTH, Role
from pihome_hub.automation import AutomationRule
from pihome_hub.devices import DeviceStatus
from pihome_hub.plan import (
    ID_PATTERN,
    MAX_AREAS,
    MAX_PLACES,
    MAX_REVISION,
    MAX_SIZE,
    MIN_SIZE,
    PlaceKind,
)
from pihome_hub.sensors import DeviceSnapshot


class RelayState(BaseModel):
    """A relay and whether its circuit is currently energised."""

    model_config = ConfigDict(frozen=True)

    id: str = Field(description="Stable identifier, as configured", examples=["porch-light"])
    label: str = Field(description="Human-readable name", examples=["Porch light"])
    on: bool = Field(description="True when the circuit is energised")
    automatic: bool = Field(
        description=(
            "False when a person has turned this relay's automation off, and true "
            "otherwise. While it is false the hub's rules leave the relay alone, and a "
            "client switching relays on the house's behalf — a camera service, say — "
            "should leave it alone too. A person can still switch it by hand."
        ),
    )
    hold_expires_at: datetime | None = Field(
        default=None,
        description=(
            "When an automation hold is due to put this relay back, or null when "
            "nothing is scheduled against it. Served so a client can show that a "
            "state has a timer running against it rather than presenting it as "
            "settled. A write to the relay cancels any hold on it, so this is "
            "always null in the response to one."
        ),
    )
    timer_ends_at: datetime | None = Field(
        default=None,
        description=(
            "When a timer a person set will switch this relay off, or null when none "
            "is running. Set with `for_seconds` on `PUT /v1/relays/{relay_id}`."
        ),
    )
    max_on_seconds: int | None = Field(
        default=None,
        description="The longest this relay may stay on, in seconds, or null for no limit",
    )
    limit_ends_at: datetime | None = Field(
        default=None,
        description="When `max_on_seconds` will switch this relay off, or null if it will not",
    )


class RelayStateRequest(BaseModel):
    """Desired state for a relay, or for every relay.

    Strict: only a JSON boolean is accepted. Pydantic would otherwise read ``"yes"``
    and ``"true"`` as true, and guessing at intent is the wrong instinct for a
    request that closes a mains circuit.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    on: bool = Field(description="True to energise, false to de-energise")


#: The longest a relay may be switched on for with ``for_seconds``: a day.
MAX_TIMER_SECONDS = 86_400


class RelaySetRequest(RelayStateRequest):
    """Desired state for one relay, optionally on a timer."""

    for_seconds: int | None = Field(
        default=None,
        ge=1,
        le=MAX_TIMER_SECONDS,
        description="With `on: true`, switch the relay off again after this many seconds",
    )

    @model_validator(mode="after")
    def _timer_needs_on(self) -> RelaySetRequest:
        if self.for_seconds is not None and not self.on:
            msg = "for_seconds is only allowed with on: true"
            raise ValueError(msg)
        return self


#: Limits run from a minute to a day.
MIN_LIMIT_SECONDS = 60
MAX_LIMIT_SECONDS = 86_400


class RelayLimitRequest(BaseModel):
    """The longest a relay may stay on, at ``PUT /v1/relays/{relay_id}/limit``."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    # Required, so a misspelt key is refused rather than read as "no limit".
    max_on_seconds: int | None = Field(
        ge=MIN_LIMIT_SECONDS,
        le=MAX_LIMIT_SECONDS,
        description="Seconds, or null to remove the limit",
    )


class RelayAutomaticRequest(BaseModel):
    """Whether the hub's rules may switch a relay, at ``PUT /v1/relays/{relay_id}/automatic``.

    Strict, like :class:`RelayStateRequest`: only a JSON boolean is accepted.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    automatic: bool = Field(
        description=(
            "False to turn the relay's automation off — which also switches it off — "
            "and true to hand it back to the rules"
        )
    )


class RelayCollection(BaseModel):
    """Every configured relay.

    Wrapped in an object rather than returned as a bare array so that later
    additions — a timestamp, a count — do not change the response's shape.
    """

    model_config = ConfigDict(frozen=True)

    relays: list[RelayState]


def _slug(value: str) -> str:
    if not ID_PATTERN.fullmatch(value):
        msg = "use lowercase letters and digits, joined by single hyphens"
        raise ValueError(msg)
    return value


def _label(value: str) -> str:
    if value != value.strip() or not value.isprintable():
        msg = "no spaces at either end, and no control or direction characters"
        raise ValueError(msg)
    return value


class PlanArea(BaseModel):
    """A room or a patch of yard on the plan, in whole grid cells."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    kind: Annotated[str, Field(max_length=32), AfterValidator(_slug)] = Field(
        description="What it is — `room`, `kitchen`, `yard`… Clients draw one they do not know "
        "as `other`",
        examples=["room"],
    )
    label: Annotated[str, Field(min_length=1, max_length=100), AfterValidator(_label)] = Field(
        examples=["Kitchen"]
    )
    x: int = Field(ge=0, description="Cells from the left")
    y: int = Field(ge=0, description="Cells from the top")
    width: int = Field(ge=1, description="In cells")
    height: int = Field(ge=1, description="In cells")


class PlanPlace(BaseModel):
    """One relay or sensor on the house plan."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    # Lax for the enum, as for ManagedRole: a JSON body can only hold its value.
    kind: Annotated[PlaceKind, Field(strict=False)]
    id: Annotated[str, Field(min_length=1, max_length=64), AfterValidator(_slug)] = Field(
        examples=["porch-light"]
    )
    x: float = Field(ge=0, le=1, description="Fraction of the plan's width, from the left")
    y: float = Field(ge=0, le=1, description="Fraction of the plan's height, from the top")


class HousePlan(BaseModel):
    """The whole plan, at ``PUT /v1/plan``. Every key is required: it replaces the lot."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    revision: int = Field(
        ge=0, le=MAX_REVISION, description="The revision the plan was read at, from `GET`"
    )
    columns: int = Field(ge=MIN_SIZE, le=MAX_SIZE)
    rows: int = Field(ge=MIN_SIZE, le=MAX_SIZE)
    areas: list[PlanArea] = Field(max_length=MAX_AREAS, description="In drawing order")
    places: list[PlanPlace] = Field(max_length=MAX_PLACES)

    @model_validator(mode="after")
    def _fits_and_places_once(self) -> HousePlan:
        for index, area in enumerate(self.areas):
            if area.x + area.width > self.columns or area.y + area.height > self.rows:
                msg = f"area {index} does not fit in the grid"
                raise ValueError(msg)
        keys = [(p.kind, p.id) for p in self.places]
        if len(keys) != len(set(keys)):
            msg = "an item is placed twice"
            raise ValueError(msg)
        return self


class PlanAreaView(BaseModel):
    """An area as stored. No rules here, so a row from an older build still reads."""

    model_config = ConfigDict(frozen=True)

    kind: str
    label: str
    x: int
    y: int
    width: int
    height: int


class PlanPlaceView(BaseModel):
    """A place as stored. No rules here, like PlanAreaView."""

    model_config = ConfigDict(frozen=True)

    kind: PlaceKind
    id: str
    x: float
    y: float


class HousePlanView(BaseModel):
    """The house plan as stored, at ``GET /v1/plan`` and in answer to ``PUT``."""

    model_config = ConfigDict(frozen=True)

    revision: int = Field(description="0 until the plan is first saved")
    columns: int
    rows: int
    areas: list[PlanAreaView] = Field(description="In drawing order")
    places: list[PlanPlaceView] = Field(description="By kind, then id")


class SensorCollection(BaseModel):
    """Every configured sensor device and its latest reading."""

    model_config = ConfigDict(frozen=True)

    sensors: list[DeviceSnapshot]


class DeviceCollection(BaseModel):
    """Every declared HTTP device, whether or not it has ever announced itself.

    Including the ones never heard from, deliberately. A device that was declared
    and has never called is the most interesting row in the list, and a collection
    built from what announced would be one that leaves it out.
    """

    model_config = ConfigDict(frozen=True)

    devices: list[DeviceStatus]


class AutomationRuleCollection(BaseModel):
    """Every configured automation rule.

    Carries no ``location``: the coordinates that block belongs to identify a home,
    and nothing here needs them.
    """

    model_config = ConfigDict(frozen=True)

    rules: list[AutomationRule]


class LoginRequest(BaseModel):
    """Credentials presented at ``POST /v1/session``.

    The lengths are generous bounds on the request rather than the rules an account
    is held to: a username that is too long or a password that is too short is
    answered ``401`` like every other wrong credential, not ``422``. Validating them
    here would make the response say which half was wrong.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    username: str = Field(max_length=200, examples=["roman"])
    password: str = Field(max_length=MAX_PASSWORD_LENGTH)


class SessionResponse(BaseModel):
    """Who the caller is, and when this session runs out.

    No token: it is in the cookie, and repeating it in a body would put it somewhere
    JavaScript can read and a proxy can log.
    """

    model_config = ConfigDict(frozen=True)

    username: str = Field(description="The account this session belongs to")
    role: Role = Field(description="What this account may do")
    expires_at: datetime = Field(description="When the session stops being accepted")


def _not_admin(role: Role) -> Role:
    if role is Role.ADMIN:
        msg = "admin is granted with pihome-hub-admin on the hub, not over HTTP"
        raise ValueError(msg)
    return role


#: A role this API will hand out: ``operator`` or ``viewer``, never ``admin``.
#:
#: Lax for this one field, because strict mode accepts only an instance of the enum
#: and a JSON body can only ever hold its value. Lax enum validation is still exact —
#: ``'VIEWER'``, ``0`` and ``['viewer']`` are all refused — so nothing is guessed at.
ManagedRole = Annotated[Role, Field(strict=False), AfterValidator(_not_admin)]


class UserResponse(BaseModel):
    """One account, as an admin sees it.

    Built from :class:`~pihome_hub.accounts.User`, which never held a password hash,
    so there is nothing here that could leak one. The numeric id stays inside the
    hub: the name is what every route and every person uses.
    """

    model_config = ConfigDict(frozen=True)

    username: str = Field(description="The name the account logs in with")
    role: Role = Field(description="What this account may do")
    disabled: bool = Field(description="Whether the account is blocked from logging in")
    created_at: datetime = Field(description="When the account was created")
    invitation_expires_at: datetime | None = Field(
        description="When the account's outstanding invitation stops working, if it has one"
    )


class UserCollection(BaseModel):
    """Every account, in the order a person reading the list would expect."""

    model_config = ConfigDict(frozen=True)

    users: list[UserResponse]


class NewUserRequest(BaseModel):
    """An account for somebody to join by invitation, at ``POST /v1/users``.

    No password field. The account is made with none anybody holds, and the way in is
    the invitation issued for it next.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    # A bound on the request, as for the login. The rule an account is held to is
    # check_username's, which answers with its own reason.
    username: str = Field(max_length=200, examples=["olya"])
    role: ManagedRole = Field(description="`operator` or `viewer`")


class UserChangeRequest(BaseModel):
    """A change to an ``operator`` or ``viewer`` account at ``PATCH /v1/users/{username}``.

    Every field is optional and absent means unchanged, but a body naming none of
    them is refused: it can only be a client that meant to send something else.
    """

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    role: ManagedRole | None = Field(
        default=None,
        description="`operator` or `viewer`. `admin` is granted on the hub's console only",
    )
    disabled: bool | None = Field(
        default=None, description="Block the account from logging in, or let it in again"
    )

    @model_validator(mode="after")
    def _names_something(self) -> UserChangeRequest:
        if self.role is None and self.disabled is None:
            msg = "name at least one of 'role' and 'disabled'"
            raise ValueError(msg)
        return self


class InvitationResponse(BaseModel):
    """A one-time token for an account, at ``POST /v1/users/{username}/invitation``.

    The one place a credential is put in a response body, and the reason is that it
    has to reach a person: the admin is shown it so that it can be passed on, as a
    link or a code. It is returned once, only its hash is kept, and it opens the
    account a single time within fifteen minutes.

    A client building a link puts it after ``#``, which a browser never sends to the
    server — so it reaches no access log and no ``Referer`` on the way back.
    """

    model_config = ConfigDict(frozen=True)

    token: str = Field(description="Present once at POST /v1/session as `invitation`")
    expires_at: datetime = Field(description="When the token stops working")


class InvitationLoginRequest(BaseModel):
    """An invitation presented at ``POST /v1/session`` instead of a password."""

    model_config = ConfigDict(frozen=True, extra="forbid", strict=True)

    invitation: str = Field(max_length=200, description="The token the invitation carried")
