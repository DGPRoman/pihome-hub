"""Process entry point — this is what the systemd unit executes.

Notable differences from a bare ``uvicorn`` command line:

* No autoreload. Under ``--reload`` any file touch restarts the process, which on
  this service means every relay drops to its power-on state — a development
  convenience with no place near mains wiring.
* ``server_header=False``, so the service does not announce its stack to anyone
  who connects.
* Host, port and log settings come from validated configuration rather than from
  arguments that can drift out of sync with the unit file.
* A misconfiguration produces a readable message in the journal, not a traceback.
"""

from __future__ import annotations

import sys
from typing import Final, NoReturn

import uvicorn
from pydantic import ValidationError

from pihome_hub.app import build_relay_service, check_configuration, create_app
from pihome_hub.automation import AutomationError
from pihome_hub.config import Settings, get_settings
from pihome_hub.devices import DeviceError
from pihome_hub.relays import RelayError
from pihome_hub.sensors import SensorError
from pihome_hub.storage import StorageError, prepare_database
from pihome_hub.web import WebClientError

#: Exit code for "started with a broken configuration", following the convention
#: that 2 means the operator got the invocation wrong.
EXIT_CONFIGURATION_ERROR: Final = 2


def _environment_variable_for(field: str) -> str:
    prefix = Settings.model_config.get("env_prefix") or ""
    return f"{prefix}{field}".upper()


def render_configuration_error(exc: ValidationError) -> str:
    """Turn a pydantic validation failure into something an operator can act on."""
    lines = ["pihome-hub: configuration is invalid", ""]

    for error in exc.errors():
        location = error["loc"]
        message = error["msg"].removeprefix("Value error, ")
        if location:
            lines.append(f"  {_environment_variable_for(str(location[0]))}: {message}")
        else:
            # A whole-model check rather than a single field, so there is no one
            # variable to blame — print the explanation on its own.
            lines.append(f"  {message}")

    lines += [
        "",
        "Set these in the environment or in a .env file beside the project:",
        "",
        "  cp .env.example .env && chmod 600 .env",
        '  python -c "import secrets; print(secrets.token_urlsafe(48))"',
        "",
        "Every setting is documented in .env.example and in README.md.",
    ]
    return "\n".join(lines)


def _exit_with(message: str, *, unexpected: bool = False) -> NoReturn:
    """Report a startup failure in one line and exit with the configuration code."""
    sys.stderr.write(f"pihome-hub: {message}\n")
    if unexpected:
        sys.stderr.write(
            "This is not an error pihome-hub expected at startup. Please report it, "
            "with this line, at https://github.com/DGPRoman/pihome-hub/issues\n"
        )
    raise SystemExit(EXIT_CONFIGURATION_ERROR) from None


def main() -> None:
    """Run the HTTP server in the foreground."""
    try:
        settings = get_settings()
    except ValidationError as exc:
        sys.stderr.write(render_configuration_error(exc) + "\n")
        raise SystemExit(EXIT_CONFIGURATION_ERROR) from None

    # Every configuration file is read before the server starts, so a mistake in one is
    # reported plainly rather than as a traceback from inside a running event loop.
    # The base classes are caught, not the config-specific subclasses: catching only
    # RelayConfigError once let gpiozero's own exceptions escape as a raw traceback
    # with the wrong exit code, which a restarting unit turns into a crash loop.
    try:
        relay_service = build_relay_service(settings)
    except (RelayError, SensorError, AutomationError, DeviceError) as exc:
        _exit_with(str(exc))

    # Past this line the pins are claimed and each relay has been driven to its
    # initial_state, so every way out of this function has to release them — the ones
    # that exit before the server starts included. A configuration error does not heal
    # itself, so a restarting unit repeated that indefinitely with the circuit held
    # where initial_state put it and shutdown_state never applied once.
    #
    # This function built the service, so this function releases it. The lifespan
    # only closes a service it created itself, so that an app handed one does not
    # pull GPIO pins out from under whoever still holds a reference.
    try:
        # prepare_database is here rather than in the lifespan for the same reason as
        # everything above: an unwritable state directory or a schema from a newer
        # build is an operator problem, and it should read as one line rather than a
        # traceback out of uvicorn's startup with an exit code the unit retries.
        try:
            check_configuration(settings, relay_service)
            prepare_database(settings.database_path)
        except (
            RelayError,
            SensorError,
            AutomationError,
            DeviceError,
            StorageError,
            WebClientError,
        ) as exc:
            _exit_with(str(exc))
        except Exception as exc:
            # Everything above names the errors it expects, which is right, and is
            # also why two of them escaped: a bare ValueError out of SunClock and a
            # PermissionError out of a chmod. Both are fixed at the source, but the
            # value of naming exceptions is that the list is incomplete on purpose,
            # and the cost of being wrong here is a crash loop with the pins held.
            # Startup only: a failure once the server is running is not a
            # configuration error and must not be reported as one.
            _exit_with(f"{type(exc).__name__}: {exc}", unexpected=True)

        uvicorn.run(
            create_app(settings, relay_service=relay_service),
            host=settings.host,
            port=settings.port,
            server_header=False,
            # The address a request came from decides its rate-limit bucket and
            # whether reading a session may renew it. X-Forwarded-For is believed
            # from a reverse proxy on this machine and from nowhere else — stated
            # here rather than left to uvicorn's default, which an environment
            # variable can widen without this code knowing.
            proxy_headers=True,
            forwarded_allow_ips="127.0.0.1",
            access_log=settings.access_log,
            # An open event stream never finishes on its own, and uvicorn waits for
            # every connection before running the lifespan's shutdown. Without a
            # limit, one phone with the app open would hold shutdown until systemd
            # gives up and kills the process, skipping the relays' shutdown states.
            timeout_graceful_shutdown=3,
            # Logging is already configured by create_app(); leave it alone.
            log_config=None,
        )
    finally:
        relay_service.close()


if __name__ == "__main__":
    main()
