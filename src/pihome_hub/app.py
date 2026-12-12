"""ASGI application factory."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import cast

from fastapi import FastAPI, HTTPException, Request
from fastapi.exception_handlers import request_validation_exception_handler
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from pihome_hub import __version__
from pihome_hub.accounts import InvitationStore, SessionStore, UnknownUserError, UserStore
from pihome_hub.android import AndroidApp
from pihome_hub.api.android import router as android_router
from pihome_hub.api.system import router as system_router
from pihome_hub.api.v1.automation import router as automation_router
from pihome_hub.api.v1.devices import announce_router
from pihome_hub.api.v1.devices import read_router as device_read_router
from pihome_hub.api.v1.events import router as events_router
from pihome_hub.api.v1.plan import router as plan_router
from pihome_hub.api.v1.relays import router as relays_router
from pihome_hub.api.v1.sensor_firmware import router as sensor_firmware_router
from pihome_hub.api.v1.sensors import ingest_router, read_router
from pihome_hub.api.v1.session import router as session_router
from pihome_hub.api.v1.users import router as users_router
from pihome_hub.automation import (
    AutomationEngine,
    AutomationError,
    RelayAutomationStore,
    RelayTimers,
    SunClock,
    load_automation,
)
from pihome_hub.config import Settings, get_settings
from pihome_hub.devices import (
    DeviceConfigError,
    DeviceRegistry,
    UndeclaredDeviceError,
    load_devices,
)
from pihome_hub.devices.poller import DevicePoller
from pihome_hub.live import RELAYS_TOPIC, LiveEvents, sensor_topic
from pihome_hub.logging import configure_logging
from pihome_hub.plan import PlanStore
from pihome_hub.ratelimit import FailureLimiter
from pihome_hub.relays import (
    RelayHardwareError,
    RelayService,
    RelayServiceClosedError,
    UnknownRelayError,
    load_relays,
)
from pihome_hub.relays.factory import create_backend
from pihome_hub.security import authenticate_any_scope
from pihome_hub.sensor_firmware import SensorFirmware
from pihome_hub.sensors import SensorStore, UnknownDeviceError, load_sensors
from pihome_hub.storage import StorageError
from pihome_hub.web import check_web_root, mount_web_client

logger = logging.getLogger(__name__)

#: Exempt from the validation handler below. Kept beside the handler that needs it
#: rather than imported from the router, so the reason travels with the exception.
LOGIN_PATH = "/v1/session"

_DESCRIPTION = """\
HTTP control plane for a Raspberry Pi wired to relay-switched circuits.

Relay control lives under `/v1` and requires the `X-API-Key` header. Hardware access
goes through a swappable backend, so the service runs unchanged — against a mock —
on a development machine with no GPIO pins.
"""


def build_relay_service(settings: Settings) -> RelayService:
    """Assemble the relay service described by ``settings``.

    Kept separate from the lifespan so that a misconfiguration surfaces before the
    server starts listening, where it can be reported as a readable message instead
    of a traceback out of an already-running event loop.
    """
    relays = load_relays(settings.relay_config_path)
    return RelayService(create_backend(settings.gpio_backend), relays)


def build_sensor_store(settings: Settings) -> SensorStore:
    """Assemble the sensor store described by ``settings``."""
    return SensorStore(load_sensors(settings.sensor_config_path))


def build_device_registry(settings: Settings) -> DeviceRegistry:
    """Assemble the device registry described by ``settings``.

    Reads the declaration; the announced half comes out of the database, which this
    does not open. A registry with no declared devices is a perfectly good one — it
    serves an empty collection and 404s every id, which is what a deployment with no
    HTTP devices should see.
    """
    return DeviceRegistry(settings.database_path, load_devices(settings.device_config_path))


def build_automation_engine(
    settings: Settings, relays: RelayService, sensors: SensorStore
) -> AutomationEngine:
    """Assemble the automation engine, validating that its rules refer to real things.

    Opens nothing: which relays have their automation off is read by the lifespan,
    once the database is known to be there.
    """
    config = load_automation(settings.automation_config_path)
    sun = SunClock(config.location) if config.location is not None else None
    return AutomationEngine(
        relays,
        config.rules,
        sun=sun,
        sensors=sensors,
        relay_automation=RelayAutomationStore(settings.database_path),
    )


def check_configuration(settings: Settings, relays: RelayService) -> None:
    """Prove the sensor and automation files are usable before the server starts.

    The engine the service runs on is built by the lifespan, inside the loop that owns
    its timers. This builds one and throws it away, because construction is where the
    reference checking lives and an engine that has scheduled nothing holds nothing to
    release. The cost is reading two small YAML files twice at startup. The alternative
    is a typo in a rule escaping as a traceback from inside uvicorn's own startup,
    which exits 3 — a code the unit treats as worth retrying, forever.

    The web root is checked here for the same reason: a bundle that is not where the
    setting says would otherwise be discovered by whoever opened the page, and read
    as a broken hub rather than as a missing build.
    """
    build_automation_engine(settings, relays, build_sensor_store(settings))
    check_device_key(settings, build_device_registry(settings))
    if settings.web_root is not None:
        check_web_root(settings.web_root)


def check_device_key(settings: Settings, devices: DeviceRegistry) -> None:
    """Refuse to start with devices declared and no key for them to announce with.

    Without one there is no value to compare an announcement against, so every
    announcement is refused — and the devices would sit there unpolled, with no
    address, reporting nothing, for a reason that is nowhere in the logs. Saying so
    at startup costs one line and turns a silent feature into a fixable message.
    """
    if not devices.configured or settings.device_api_key is not None:
        return
    declared = ", ".join(sorted(devices.configured))
    msg = (
        f"{settings.device_config_path} declares {declared}, but PIHOME_DEVICE_API_KEY "
        "is not set. Devices announce their address with that key, and without it "
        "every announcement is refused. Generate one: "
        'python -c "import secrets; print(secrets.token_urlsafe(48))"'
    )
    raise DeviceConfigError(msg)


def _restore_automatic(engine: AutomationEngine) -> None:
    """Give the engine back the relays a person turned automation off for.

    Not fatal, for the reason the device housekeeping in the lifespan is not: a
    database this cannot read is reported by ``prepare_database`` before the server
    starts, and refusing to start here would take the rules away from every relay to
    keep them away from one. An error rather than a warning, though, because unlike
    that housekeeping this leaves a person's instruction unkept.
    """
    try:
        turned_off = engine.restore_automatic()
    except StorageError:
        logger.exception(
            "could not read which relays have automation off; every relay starts automatic"
        )
        return
    if turned_off:
        logger.info("automation is off for some relays", extra={"relays": sorted(turned_off)})


def _restore_limits(timers: RelayTimers) -> None:
    """Read the relays' limits back. Not fatal, like ``_restore_automatic``."""
    try:
        timers.restore_limits()
    except StorageError:
        logger.exception("could not read the relays' limits; no relay has one this run")


def _start_live(
    app: FastAPI,
    service: RelayService,
    engine: AutomationEngine,
    timers: RelayTimers,
    sensors: SensorStore,
) -> Callable[[], None]:
    """Start telling open clients about changes. Returns what stops it.

    The relay service, engine and sensor store say what changed; this passes it on
    to every open event stream. The listeners are removed again on the way out,
    because a relay service or sensor store handed in by a caller outlives this app.
    Call inside the running loop.
    """
    live = LiveEvents()
    live.bind(asyncio.get_running_loop())
    app.state.live = live

    def relays_changed() -> None:
        live.notify(RELAYS_TOPIC)

    def sensor_reported(device_id: str) -> None:
        live.notify(sensor_topic(device_id))

    service.add_listener(relays_changed)
    engine.add_listener(relays_changed)
    timers.add_listener(relays_changed)
    sensors.add_listener(sensor_reported)

    def stop() -> None:
        live.close()
        service.remove_listener(relays_changed)
        engine.remove_listener(relays_changed)
        timers.remove_listener(relays_changed)
        sensors.remove_listener(sensor_reported)

    return stop


@asynccontextmanager
async def _lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Acquire and release the relay service for the lifetime of the process.

    Only a service this lifespan built is closed by it. A caller that supplied one
    keeps ownership: closing it here would release GPIO pins that the caller — a
    test with two clients over one service, or an embedder — still expects to work,
    and a closed service reads as stale and raises on the next write.
    """
    settings: Settings = app.state.settings

    owned = getattr(app.state, "relays", None) is None
    if owned:
        app.state.relays = build_relay_service(settings)

    service: RelayService = app.state.relays

    if getattr(app.state, "sensors", None) is None:
        app.state.sensors = build_sensor_store(settings)
    sensors: SensorStore = app.state.sensors

    # The engine holds asyncio tasks, so it is always built here — inside the running
    # loop — rather than handed in from a synchronous caller.
    if getattr(app.state, "automation", None) is None:
        app.state.automation = build_automation_engine(settings, service, sensors)
    engine: AutomationEngine = app.state.automation
    # Before the first reading can arrive, or a rule would switch on a light somebody
    # told the house to leave alone.
    _restore_automatic(engine)

    timers = RelayTimers(service, store=RelayAutomationStore(settings.database_path))
    _restore_limits(timers)
    timers.start()
    app.state.timers = timers

    stop_live = _start_live(app, service, engine, timers, sensors)

    if getattr(app.state, "devices", None) is None:
        app.state.devices = build_device_registry(settings)
    devices: DeviceRegistry = app.state.devices
    # A device an operator removed from the file is one this hub stops talking to,
    # and stops holding a key for. Done here rather than lazily so it happens once
    # per run instead of on whichever request looked first.
    #
    # Never fatal. This is housekeeping, and a hub that refused to switch a relay
    # because it could not tidy a table it may have no rows in would be trading a
    # working service for a neat one. A database that is genuinely unusable is
    # reported by prepare_database before the server starts, and by a 503 from any
    # route that needs it.
    try:
        forgotten = devices.forget_undeclared()
    except StorageError:
        logger.warning("could not drop devices no longer declared", exc_info=True)
    else:
        if forgotten:
            logger.info("dropped devices no longer declared", extra={"count": forgotten})

    # Nothing to ask means nothing to start. A loop waking every interval to find no
    # targets is not free on a Pi, and its absence from the logs is accurate.
    poller: DevicePoller | None = None
    if devices.configured:
        poller = DevicePoller(
            devices,
            interval_seconds=settings.device_poll_seconds,
            timeout_seconds=settings.device_poll_timeout_seconds,
        )
        poller.start()

    logger.info(
        "pihome-hub starting",
        extra={
            "version": __version__,
            "backend": settings.gpio_backend,
            "relays": len(service.configured),
            "sensors": len(sensors.configured),
            "automation_rules": len(engine.rules),
            "devices": len(devices.configured),
            "docs_enabled": settings.docs_enabled,
        },
    )
    try:
        yield
    finally:
        # The poller first: it is the only thing here that both holds a socket and
        # writes to the database, and letting a cycle land after the rest has gone
        # is how shutdown produces a traceback nobody can act on.
        stop_live()
        if poller is not None:
            await poller.aclose()
        # Cancel pending holds next: a revert firing against a closed relay service
        # would be a confusing traceback on the way out.
        await timers.aclose()
        app.state.timers = None
        await engine.aclose()
        app.state.automation = None
        if owned:
            service.close()
            app.state.relays = None
        logger.info("pihome-hub stopped")


async def _not_found_handler(request: Request, exc: Exception) -> JSONResponse:
    """Map an unknown relay, device or account to 404 rather than letting it become a 500."""
    return JSONResponse(status_code=404, content={"detail": str(exc)})


async def _unavailable_handler(request: Request, exc: Exception) -> JSONResponse:
    """Map a subsystem that has failed to 503 rather than to an unhandled 500.

    These are not the caller's fault and are not fixed by changing the request:
    a relay that stopped answering, a state directory that went read-only, an
    automation engine that could not run. 503 says "not now" — which is true, and
    which a client can act on — where 500 says "this service is broken" and
    invites a retry of exactly the same shape.

    The body does not vary with the cause. The detail lands in the log, where the
    operator is, rather than in a response, where an authenticated caller who
    cannot fix it would only learn the service's file paths and pin numbers.
    """
    logger.error("a subsystem failed while serving a request", exc_info=exc)
    return JSONResponse(
        status_code=503,
        content={"detail": "The hub could not complete the request. Check its logs."},
    )


async def _validation_handler(request: Request, exc: Exception) -> JSONResponse:
    """Answer 401 before 422 when the caller never proved who it was.

    FastAPI reads and parses the request body *before* solving dependencies, so a
    body that is not valid JSON raises here without authentication ever running. That
    made a malformed body a route-existence oracle: 422 for a real path taking a body,
    404 for one that does not — usable with no key and never counted by the limiter.

    Authentication is therefore re-checked at this boundary, and a failure is recorded
    so probing costs the same as any other failed attempt.
    """
    if not request.url.path.startswith("/v1") or request.url.path == LOGIN_PATH:
        # The login route is exempt because it is the one path under /v1 that takes no
        # credential: demanding a key to explain a malformed login body would make the
        # way in reachable only by callers who already have another way in. It leaks
        # nothing the oracle above was about — that was discovering *which* paths
        # exist, and this one is documented.
        return await request_validation_exception_handler(
            request, cast(RequestValidationError, exc)
        )

    try:
        authenticate_any_scope(request)
    except HTTPException as auth_error:
        return JSONResponse(
            status_code=auth_error.status_code,
            content={"detail": auth_error.detail},
            headers=auth_error.headers,
        )

    return await request_validation_exception_handler(request, cast(RequestValidationError, exc))


def create_app(
    settings: Settings | None = None,
    *,
    relay_service: RelayService | None = None,
) -> FastAPI:
    """Build the ASGI application.

    Both dependencies can be supplied explicitly so tests — and ``__main__`` —
    construct an app without touching the process environment or the filesystem.

    Ownership follows construction: a ``relay_service`` passed in here belongs to the
    caller, who must close it. Omit it and the lifespan builds one and closes it.
    """
    resolved = settings if settings is not None else get_settings()
    configure_logging(resolved.log_level, json_output=resolved.log_json)

    app = FastAPI(
        title="pihome-hub",
        description=_DESCRIPTION,
        version=__version__,
        lifespan=_lifespan,
        # Documentation endpoints are opt-in. A public deployment should not hand
        # out a machine-readable map of its own routes.
        docs_url="/docs" if resolved.docs_enabled else None,
        openapi_url="/openapi.json" if resolved.docs_enabled else None,
        redoc_url=None,
        # Slash redirection happens during routing, before dependencies run, so with
        # it enabled an unauthenticated caller gets a 307 for a real path and a 404
        # for a fake one — a route-existence oracle that sidesteps the API key. It
        # also turns a POST into a follow-the-redirect round trip. Off: one canonical
        # spelling per route.
        redirect_slashes=False,
    )
    app.state.settings = resolved
    app.state.auth_limiter = FailureLimiter(
        max_failures=resolved.auth_max_failures,
        window_seconds=resolved.auth_failure_window_seconds,
    )
    # Accounts and sessions are rows in a file this does not create: __main__ calls
    # prepare_database() before the server starts, so a state directory it cannot
    # write is reported there rather than at whichever request needed an account.
    app.state.users = UserStore(resolved.database_path)
    app.state.invitations = InvitationStore(resolved.database_path)
    app.state.sessions = SessionStore(
        resolved.database_path,
        lifetime=timedelta(seconds=resolved.session_lifetime_seconds),
    )
    app.state.plan = PlanStore(resolved.database_path)
    app.state.android_app = AndroidApp(resolved.android_app_path)
    app.state.sensor_firmware = SensorFirmware(resolved.sensor_firmware_path)
    if relay_service is not None:
        app.state.relays = relay_service

    app.add_exception_handler(UnknownRelayError, _not_found_handler)
    app.add_exception_handler(UnknownDeviceError, _not_found_handler)
    app.add_exception_handler(UndeclaredDeviceError, _not_found_handler)
    app.add_exception_handler(UnknownUserError, _not_found_handler)
    # Registered by the specific class, not by RelayError or SensorError: those are
    # the base classes of the two above, and a handler on a base class would swallow
    # the 404s into 503s.
    app.add_exception_handler(RelayHardwareError, _unavailable_handler)
    # Reachable in the window where a request is in flight as the process shuts
    # down. 503 rather than an unhandled 500: the hub genuinely cannot serve it,
    # and it is about to stop being there at all.
    app.add_exception_handler(RelayServiceClosedError, _unavailable_handler)
    app.add_exception_handler(StorageError, _unavailable_handler)
    app.add_exception_handler(AutomationError, _unavailable_handler)
    app.add_exception_handler(RequestValidationError, _validation_handler)
    app.include_router(system_router)
    app.include_router(android_router)
    app.include_router(session_router)
    app.include_router(users_router)
    app.include_router(relays_router)
    # Before the sensor reads, whose /v1/sensors/{device_id} would match it.
    app.include_router(sensor_firmware_router)
    app.include_router(read_router)
    app.include_router(events_router)
    app.include_router(ingest_router)
    app.include_router(automation_router)
    app.include_router(device_read_router)
    app.include_router(announce_router)
    app.include_router(plan_router)

    # Last, and only if asked for. The mount answers every path the routes above
    # did not, so anything registered after it would be unreachable.
    if resolved.web_root is not None:
        mount_web_client(app, resolved.web_root)

    return app
