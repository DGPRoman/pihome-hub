"""Guards that keep ``deploy/`` agreeing with the code it installs and starts.

The suite can neither start a unit nor run the installer, so what is checked here is
the small set of places where those two files restate a fact that lives in Python —
the exit code that must not be retried, the console script, the example config the
installer copies — plus two sandbox options that would break relays without breaking
anything a test would otherwise notice. Each is easy to change on one side only, and
the failure would surface on a Raspberry Pi rather than in CI.
"""

from __future__ import annotations

import re
import tomllib
from configparser import ConfigParser
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from pihome_hub.__main__ import EXIT_CONFIGURATION_ERROR
from pihome_hub.config import Settings
from pihome_hub.self_update import DEFAULT_DATABASE, DEFAULT_HEALTH_URL, DEFAULT_ROOT, UNIT
from tests.conftest import build_settings

REPO_ROOT = Path(__file__).resolve().parents[1]
UNIT_PATH = REPO_ROOT / "deploy" / "pihome-hub.service"
INSTALLER_PATH = REPO_ROOT / "deploy" / "install.sh"

#: Options that would tighten the sandbox past what gpiozero can work with, mapped to
#: the values that leave the hardware reachable if one is ever spelled out.
_SAFE_SANDBOX_VALUES = {
    # Hides /dev/gpiochip0.
    "PrivateDevices": {"no", "false", "off", "0"},
    # Hides /proc/device-tree, which gpiozero reads to identify the board.
    "ProcSubset": {"all"},
}


class _UnitParser(ConfigParser):
    """``ConfigParser`` in systemd's dialect."""

    def optionxform(self, optionstr: str) -> str:
        """Preserve case — systemd keys are ``CamelCase`` and case-sensitive."""
        return optionstr


@pytest.fixture(scope="module")
def service() -> dict[str, str]:
    """The unit's ``[Service]`` section."""
    # systemd lets a key repeat, and does not %-interpolate values the way
    # configparser assumes, so both of those defaults are turned off.
    parser = _UnitParser(strict=False, interpolation=None)
    parser.read_string(UNIT_PATH.read_text(encoding="utf-8"))
    return dict(parser["Service"])


@pytest.fixture(scope="module")
def script() -> str:
    """The installer, as text."""
    return INSTALLER_PATH.read_text(encoding="utf-8")


class TestUnitMatchesTheCode:
    def test_a_broken_configuration_is_not_retried(self, service: dict[str, str]) -> None:
        assert str(EXIT_CONFIGURATION_ERROR) in service["RestartPreventExitStatus"].split()

    def test_it_starts_a_console_script_the_package_installs(self, service: dict[str, str]) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))

        assert Path(service["ExecStart"]).name in pyproject["project"]["scripts"]


class TestTheUnitGivesTheServiceSomewhereToWrite:
    def test_it_declares_a_state_directory(self, service: dict[str, str]) -> None:
        """ProtectSystem=strict leaves nothing writable without one."""
        assert service.get("StateDirectory") == "pihome-hub"

    def test_the_state_directory_is_not_world_readable(self, service: dict[str, str]) -> None:
        """It holds password hashes and live session tokens; 0755 is the default."""
        assert service.get("StateDirectoryMode") == "0700"

    def test_the_database_default_follows_the_unit(
        self, service: dict[str, str], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """The path is derived from STATE_DIRECTORY, which systemd exports from this."""
        state_directory = Path("/var/lib") / service["StateDirectory"]
        monkeypatch.setenv("STATE_DIRECTORY", str(state_directory))

        assert build_settings().database_path.parent == state_directory

    def test_lgpio_writes_into_the_runtime_directory(self, service: dict[str, str]) -> None:
        """Left to itself it writes into the working directory, which is read-only."""
        runtime_directory = Path("/run") / service["RuntimeDirectory"]

        assert f"LG_WD={runtime_directory}" in service["Environment"].split()

    def test_the_runtime_directory_is_not_world_readable(self, service: dict[str, str]) -> None:
        assert service.get("RuntimeDirectoryMode") == "0700"


class TestSandboxLeavesTheHardwareReachable:
    @pytest.mark.parametrize("option", sorted(_SAFE_SANDBOX_VALUES))
    def test_option_hiding_the_hardware_is_not_enabled(
        self, service: dict[str, str], option: str
    ) -> None:
        value = service.get(option)

        assert value is None or value.casefold() in _SAFE_SANDBOX_VALUES[option]

    def test_a_gpio_character_device_is_allowed_back(self, service: dict[str, str]) -> None:
        assert "gpiochip" in service["DeviceAllow"]


class TestInstallerMatchesTheCode:
    def test_every_example_config_it_copies_exists(self, script: str) -> None:
        referenced = re.findall(r'\$REPO_ROOT/(config/[^"\s]+)', script)

        assert referenced, "the installer no longer copies any example config"
        for relative in referenced:
            assert (REPO_ROOT / relative).is_file()

    def test_the_admin_tool_it_installs_is_one_the_package_installs(self, script: str) -> None:
        pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        run = re.findall(r"STATE_DIRECTORY=\$STATE_DIR \$VENV/bin/([\w-]+)", script)

        assert run, "the installer no longer puts the admin tool on the PATH"
        assert set(run) <= set(pyproject["project"]["scripts"])

    def test_the_admin_tool_finds_the_state_directory_the_unit_declares(self, script: str) -> None:
        """At a shell nothing exports STATE_DIRECTORY, so the wrapper has to."""
        assert 'STATE_DIR="/var/lib/$(unit_value StateDirectory)"' in script
        assert script.count("STATE_DIRECTORY=$STATE_DIR") == 2

    def test_its_port_fallback_is_the_configured_default(self, script: str) -> None:
        # Only reached for a hub.env written before the installer existed, which is
        # exactly why nothing would notice the two drifting apart.
        fallback = re.search(r"port:-(\d+)", script)

        assert fallback is not None
        assert int(fallback.group(1)) == Settings.model_fields["port"].default


def _unit(name: str) -> _UnitParser:
    parser = _UnitParser(strict=False, interpolation=None)
    parser.read_string((REPO_ROOT / "deploy" / name).read_text(encoding="utf-8"))
    return parser


def _exec_starts(name: str) -> list[str]:
    """Every ``ExecStart=``, in order: configparser keeps only the last of a repeated key."""
    text = (REPO_ROOT / "deploy" / name).read_text(encoding="utf-8")
    return re.findall(r"^ExecStart=(.+)$", text, flags=re.MULTILINE)


@pytest.fixture(scope="module")
def update() -> dict[str, str]:
    """The app update unit's ``[Service]`` section."""
    return dict(_unit("pihome-hub-app-update.service")["Service"])


class TestTheAppUpdateUnits:
    """The daily fetch of the app and the firmware writes where the hub reads, as the hub."""

    def test_it_runs_as_the_hub_and_in_its_state_directory(
        self, update: dict[str, str], service: dict[str, str]
    ) -> None:
        for key in ("User", "Group", "StateDirectory", "StateDirectoryMode"):
            assert update[key] == service[key], key

    def test_it_updates_the_app_and_the_firmware_from_the_hubs_virtualenv(
        self, service: dict[str, str]
    ) -> None:
        """Each prefixed with "-", so one failing neither stops the other nor fails both."""
        venv_bin = service["ExecStart"].rsplit("/", 1)[0]
        assert _exec_starts("pihome-hub-app-update.service") == [
            f"-{venv_bin}/pihome-hub-admin app update",
            f"-{venv_bin}/pihome-hub-admin firmware update",
        ]

    def test_it_is_not_given_the_keys(self, update: dict[str, str]) -> None:
        assert "EnvironmentFile" not in update

    def test_the_timer_starts_it_daily_and_catches_up(self) -> None:
        timer = _unit("pihome-hub-app-update.timer")["Timer"]
        assert timer["OnCalendar"] == "daily"
        assert timer["Persistent"] == "true"

    def test_the_installer_installs_and_starts_both(self, script: str) -> None:
        assert "APP_UPDATE_UNITS=(pihome-hub-app-update.service pihome-hub-app-update.timer)" in (
            script
        )
        assert 'systemctl enable --now "$APP_UPDATE_TIMER"' in script


@pytest.fixture(scope="module")
def self_update() -> dict[str, str]:
    """The hub's own update unit's ``[Service]`` section."""
    return dict(_unit("pihome-hub-self-update.service")["Service"])


class TestTheSelfUpdateUnits:
    """The daily update of the hub: root for /opt, the database and the restart, nothing else."""

    def test_it_runs_as_root_to_write_the_checkout_the_hub_cannot(
        self, self_update: dict[str, str]
    ) -> None:
        assert "User" not in self_update

    def test_it_runs_the_admin_tool_from_the_hubs_virtualenv(
        self, self_update: dict[str, str], service: dict[str, str]
    ) -> None:
        venv_bin = service["ExecStart"].rsplit("/", 1)[0]
        assert self_update["ExecStart"] == f"{venv_bin}/pihome-hub-admin hub update"

    def test_it_updates_the_checkout_the_hub_runs_from(
        self, self_update: dict[str, str], service: dict[str, str]
    ) -> None:
        assert Path(service["WorkingDirectory"]) == DEFAULT_ROOT
        assert service["WorkingDirectory"] in self_update["ReadWritePaths"].split()
        assert self_update["ProtectSystem"] == "strict"

    def test_it_reaches_the_database_it_copies_aside(
        self, self_update: dict[str, str], service: dict[str, str]
    ) -> None:
        state = f"/var/lib/{service['StateDirectory']}"
        assert Path(state) / "hub.db" == DEFAULT_DATABASE
        assert (
            DEFAULT_DATABASE.name
            == Settings.model_fields["database_path"].get_default(call_default_factory=True).name
        )
        writable = {path.lstrip("-") for path in self_update["ReadWritePaths"].split()}
        assert writable == {service["WorkingDirectory"], state}

    def test_it_restarts_the_hubs_unit(self) -> None:
        assert UNIT_PATH.name == UNIT

    def test_it_probes_the_hubs_default_port(self) -> None:
        port = urlsplit(DEFAULT_HEALTH_URL).port
        assert port == Settings.model_fields["port"].default

    def test_it_cannot_see_the_keys(
        self, self_update: dict[str, str], service: dict[str, str]
    ) -> None:
        assert "EnvironmentFile" not in self_update
        hidden = {path.lstrip("-") for path in self_update["InaccessiblePaths"].split()}
        assert str(Path(service["EnvironmentFile"]).parent) in hidden

    def test_it_keeps_only_the_capabilities_the_database_needs(
        self, self_update: dict[str, str]
    ) -> None:
        assert set(self_update["CapabilityBoundingSet"].split()) == {
            "CAP_DAC_OVERRIDE",
            "CAP_CHOWN",
        }
        assert self_update["NoNewPrivileges"] == "yes"

    def test_what_it_installs_stays_readable_by_the_hub(self, self_update: dict[str, str]) -> None:
        assert self_update["UMask"] == "0022"

    def test_the_timer_runs_it_daily_and_catches_up(self) -> None:
        timer = _unit("pihome-hub-self-update.timer")["Timer"]
        assert timer["OnCalendar"].startswith("*-*-* ")
        assert timer["Persistent"] == "true"

    def test_the_installer_installs_and_starts_both(self, script: str) -> None:
        assert (
            "SELF_UPDATE_UNITS=(pihome-hub-self-update.service pihome-hub-self-update.timer)"
            in script
        )
        assert '"${SELF_UPDATE_UNITS[@]}"' in script
        assert 'systemctl enable --now "$SELF_UPDATE_TIMER"' in script

    def test_ci_verifies_both(self) -> None:
        ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        assert "deploy/pihome-hub-self-update.service deploy/pihome-hub-self-update.timer" in ci
