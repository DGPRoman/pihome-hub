"""Relay control routes.

Idempotent operations use ``PUT`` with the desired state; ``toggle`` is a ``POST``
because its result depends on the state it finds, so replaying it is not safe.

Collection-wide routes are registered before the per-relay ones. Both shapes are
unambiguous today — the group routes have one path segment where the per-relay
routes have two — but the ordering keeps that true if a route is ever added.
"""

from __future__ import annotations

import logging

from fastapi import APIRouter, Request

from pihome_hub.api.v1.schemas import (
    RelayAutomaticRequest,
    RelayCollection,
    RelayLimitRequest,
    RelaySetRequest,
    RelayState,
    RelayStateRequest,
)
from pihome_hub.automation import AutomationEngine, AutomationUnavailableError, RelayTimers
from pihome_hub.relays import RelayConfig, RelayService
from pihome_hub.security import OperatorRequired, ViewerRequired

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/v1/relays",
    tags=["relays"],
    # Reading the house is the floor. Each route that changes it adds the stricter
    # requirement of its own below; both run, and the stricter one decides.
    dependencies=[ViewerRequired],
    responses={
        401: {"description": "Not authenticated"},
        403: {"description": "The account is not allowed to do that"},
        429: {"description": "Too many failed authentication attempts"},
    },
)


def _service(request: Request) -> RelayService:
    service: RelayService = request.app.state.relays
    return service


def _automation(request: Request) -> AutomationEngine | None:
    engine: AutomationEngine | None = getattr(request.app.state, "automation", None)
    return engine


def _timers(request: Request) -> RelayTimers | None:
    timers: RelayTimers | None = getattr(request.app.state, "timers", None)
    return timers


def _release_holds(request: Request, *relay_ids: str) -> None:
    """Drop any automation revert aimed at these relays.

    An operator's write is the last word. A rule that fired with ``hold_seconds``
    has a countdown running to undo itself; without this, that countdown also
    undoes an instruction that arrived *after* it — the rule switches a light on,
    the operator says "stay on", and the hold switches it off anyway.

    Called before the write rather than after. The relay is being taken out of
    automation's hands the moment the request is accepted, whether or not the
    hardware then cooperates, and doing it first leaves no window in which an
    expiring hold could act on a relay the operator has already claimed.
    """
    timers = _timers(request)
    if timers is not None:
        for relay_id in relay_ids:
            timers.cancel(relay_id)
    engine = _automation(request)
    if engine is None:
        return
    for relay_id in relay_ids:
        if engine.release_hold(relay_id):
            logger.info(
                "automation hold released by an operator write",
                extra={"relay_id": relay_id},
            )


def _state(
    relay: RelayConfig,
    *,
    on: bool,
    engine: AutomationEngine | None,
    timers: RelayTimers | None,
) -> RelayState:
    return RelayState(
        id=relay.id,
        label=relay.label,
        on=on,
        # No engine means no rule is running to switch anything, which is the
        # default the field states. It is absent only while the service shuts down.
        automatic=True if engine is None else engine.automatic(relay.id),
        hold_expires_at=None if engine is None else engine.hold_expiry(relay.id),
        timer_ends_at=None if timers is None else timers.ends_at(relay.id),
        max_on_seconds=None if timers is None else timers.limit(relay.id),
        limit_ends_at=None if timers is None else timers.limit_ends_at(relay.id),
    )


def _collection(request: Request, service: RelayService) -> RelayCollection:
    return relay_collection(service, _automation(request), _timers(request))


def relay_collection(
    service: RelayService, engine: AutomationEngine | None, timers: RelayTimers | None = None
) -> RelayCollection:
    """Every relay as the API represents it. Shared with the event stream."""
    state = service.status()
    return RelayCollection(
        relays=[
            _state(relay, on=state[relay.id], engine=engine, timers=timers)
            for relay in service.configured.values()
        ]
    )


def _one(request: Request, service: RelayService, relay_id: str) -> RelayState:
    relay = service.config_for(relay_id)
    return _state(
        relay,
        on=service.state_of(relay.id),
        engine=_automation(request),
        timers=_timers(request),
    )


@router.get("", summary="List every relay and its state")
def list_relays(request: Request) -> RelayCollection:
    return _collection(request, _service(request))


@router.put(
    "",
    summary="Set every relay to the same state",
    dependencies=[OperatorRequired],
)
def set_all_relays(request: Request, desired: RelayStateRequest) -> RelayCollection:
    service = _service(request)
    _release_holds(request, *service.configured)
    if desired.on:
        service.turn_on_all()
    else:
        service.turn_off_all()
    logger.info("all relays set", extra={"on": desired.on})
    return _collection(request, service)


@router.post(
    "/toggle",
    summary="Invert every relay independently",
    dependencies=[OperatorRequired],
)
def toggle_all_relays(request: Request) -> RelayCollection:
    service = _service(request)
    _release_holds(request, *service.configured)
    service.toggle_all()
    logger.info("all relays toggled")
    return _collection(request, service)


@router.get(
    "/{relay_id}",
    summary="Read one relay",
    responses={404: {"description": "No relay with that id is configured"}},
)
def get_relay(request: Request, relay_id: str) -> RelayState:
    return _one(request, _service(request), relay_id)


@router.put(
    "/{relay_id}",
    summary="Set one relay to a state",
    dependencies=[OperatorRequired],
    responses={404: {"description": "No relay with that id is configured"}},
)
def set_relay(request: Request, relay_id: str, desired: RelaySetRequest) -> RelayState:
    service = _service(request)
    # 404 first: releasing a hold on an id nobody configured would be a no-op, but
    # doing it before the id is checked reads as though unknown ids were expected.
    service.config_for(relay_id)
    _release_holds(request, relay_id)
    if desired.for_seconds is not None:
        timers = _timers(request)
        if timers is None:
            raise AutomationUnavailableError
        timers.turn_on_for(relay_id, desired.for_seconds)
    elif desired.on:
        service.turn_on(relay_id)
    else:
        service.turn_off(relay_id)
    logger.info(
        "relay set",
        extra={"relay_id": relay_id, "on": desired.on, "for_seconds": desired.for_seconds},
    )
    return _one(request, service, relay_id)


@router.post(
    "/{relay_id}/toggle",
    summary="Invert one relay",
    dependencies=[OperatorRequired],
    responses={404: {"description": "No relay with that id is configured"}},
)
def toggle_relay(request: Request, relay_id: str) -> RelayState:
    service = _service(request)
    service.config_for(relay_id)
    _release_holds(request, relay_id)
    new_state = service.toggle(relay_id)
    logger.info("relay toggled", extra={"relay_id": relay_id, "on": new_state})
    return _one(request, service, relay_id)


@router.put(
    "/{relay_id}/automatic",
    summary="Turn one relay's automation off, or back on",
    description=(
        "Off releases any automation hold on the relay and switches it off if it is "
        "on; from then on the hub's rules leave it alone until automation is turned "
        "back on. On switches nothing. The choice is stored and survives a restart."
    ),
    dependencies=[OperatorRequired],
    responses={404: {"description": "No relay with that id is configured"}},
)
def set_relay_automatic(
    request: Request, relay_id: str, desired: RelayAutomaticRequest
) -> RelayState:
    service = _service(request)
    service.config_for(relay_id)
    engine = _automation(request)
    if engine is None:
        raise AutomationUnavailableError
    # The engine rather than this route: what turning automation off has to do —
    # store the choice, release the hold, switch the light off — must be one step
    # against a rule firing at the same moment, and only the engine can make it one.
    engine.set_automatic(relay_id, automatic=desired.automatic)
    logger.info(
        "relay automation set", extra={"relay_id": relay_id, "automatic": desired.automatic}
    )
    return _one(request, service, relay_id)


@router.put(
    "/{relay_id}/limit",
    summary="Set the longest one relay may stay on",
    description=(
        "From then on the hub switches the relay off once it has been on this long, "
        "whoever switched it on. A relay already on counts from now. Stored; null removes it."
    ),
    dependencies=[OperatorRequired],
    responses={404: {"description": "No relay with that id is configured"}},
)
def set_relay_limit(request: Request, relay_id: str, desired: RelayLimitRequest) -> RelayState:
    service = _service(request)
    service.config_for(relay_id)
    timers = _timers(request)
    if timers is None:
        raise AutomationUnavailableError
    timers.set_limit(relay_id, desired.max_on_seconds)
    logger.info(
        "relay limit set", extra={"relay_id": relay_id, "max_on_seconds": desired.max_on_seconds}
    )
    return _one(request, service, relay_id)
