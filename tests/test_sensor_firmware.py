"""The sensor-node's firmware, offered to sensors updating over the air, and how it gets there."""

from __future__ import annotations

import hashlib
import os
import re
from collections.abc import Iterator
from http import HTTPStatus
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pihome_hub.admin import main
from pihome_hub.app import create_app
from pihome_hub.relays import RelayService
from pihome_hub.sensor_firmware import (
    FIRMWARE_MEDIA_TYPE,
    NotFirmwareError,
    SensorFirmware,
    check_firmware,
    install_firmware,
    read_app_description,
    version_key,
)
from pihome_hub.storage import prepare_database
from tests.conftest import RELAY_HEADERS, SENSOR_HEADERS, build_settings
from tests.esp_image import esp_image, write_image

ROUTES = ("/v1/sensors/firmware", "/v1/sensors/firmware.bin")


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


@pytest.fixture
def firmware_path(tmp_path: Path) -> Path:
    return tmp_path / "state" / "sensor-firmware.bin"


@pytest.fixture
def hub(firmware_path: Path, relay_service: RelayService) -> Iterator[TestClient]:
    settings = build_settings(sensor_firmware_path=firmware_path)
    prepare_database(settings.database_path)
    with TestClient(create_app(settings, relay_service=relay_service)) as client:
        yield client


@pytest.fixture
def installed(tmp_path: Path, firmware_path: Path) -> Path:
    install_firmware(write_image(tmp_path / "release.bin"), firmware_path)
    return firmware_path


class TestTheImageDescribesItself:
    def test_its_version_and_project_are_read(self, tmp_path: Path) -> None:
        image = write_image(tmp_path / "x.bin", esp_image("1.12.3"))
        assert read_app_description(image) == ("1.12.3", "pihome-sensor-node")

    def test_a_string_filling_its_field_needs_no_terminator(self, tmp_path: Path) -> None:
        image = write_image(tmp_path / "x.bin", esp_image("v" + "9" * 31))
        assert read_app_description(image)[0] == "v" + "9" * 31

    @pytest.mark.parametrize(
        ("image", "reason"),
        [
            (b"", "not an ESP32 app image"),
            (b"PK\x03\x04" + bytes(400), "not an ESP32 app image"),
            (esp_image(image_magic=0xE8), "not an ESP32 app image"),
            (esp_image()[:100], "not an ESP32 app image"),
            (esp_image(segments=0), "no app description"),
            (esp_image(desc_magic=0xABCD5433), "no app description"),
            (esp_image(""), "no version"),
            (esp_image(project=""), "no project name"),
            (esp_image("0.2.0\xff"), "unreadable version"),
        ],
    )
    def test_anything_else_is_refused(self, tmp_path: Path, image: bytes, reason: str) -> None:
        with pytest.raises(NotFirmwareError, match=reason):
            read_app_description(write_image(tmp_path / "x.bin", image))

    def test_a_missing_file(self, tmp_path: Path) -> None:
        with pytest.raises(NotFirmwareError, match="not a file"):
            read_app_description(tmp_path / "nowhere.bin")

    def test_firmware_for_another_project_is_refused(self, tmp_path: Path) -> None:
        image = write_image(tmp_path / "radio.bin", esp_image(project="esp32-internet-radio"))

        with pytest.raises(NotFirmwareError, match="not 'pihome-sensor-node'"):
            check_firmware(image)

    def test_a_refused_file_leaves_the_installed_one_as_it_was(
        self, tmp_path: Path, installed: Path
    ) -> None:
        before = installed.read_bytes()

        with pytest.raises(NotFirmwareError):
            install_firmware(write_image(tmp_path / "x.bin", b"oops"), installed)

        assert installed.read_bytes() == before
        assert [path.name for path in installed.parent.iterdir()] == ["sensor-firmware.bin"]

    @pytest.mark.parametrize(
        ("version", "key"),
        [("0.2.0", (0, 2, 0)), ("v1.10.3", (1, 10, 3)), ("1.2", None), ("1.2.3-rc1", None)],
    )
    def test_versions_compare_as_integers(
        self, version: str, key: tuple[int, int, int] | None
    ) -> None:
        assert version_key(version) == key


class TestNothingIsOfferedUntilFirmwareIsInstalled:
    @pytest.mark.parametrize("path", ROUTES)
    def test_both_routes_are_a_json_404(self, hub: TestClient, path: str) -> None:
        response = hub.get(path, headers=SENSOR_HEADERS)

        assert response.status_code == HTTPStatus.NOT_FOUND
        assert "pihome-hub-admin firmware" in response.json()["detail"]

    def test_a_file_that_is_not_firmware_is_not_offered(
        self, hub: TestClient, firmware_path: Path
    ) -> None:
        firmware_path.parent.mkdir(parents=True)
        firmware_path.write_bytes(b"not firmware")

        assert hub.get(ROUTES[0], headers=SENSOR_HEADERS).status_code == HTTPStatus.NOT_FOUND


class TestOnlyTheSensorKeyIsAccepted:
    @pytest.mark.parametrize("path", ROUTES)
    @pytest.mark.parametrize(
        "headers",
        [{}, {"X-API-Key": "wrong"}, RELAY_HEADERS],
        ids=["no key", "a wrong key", "the relay key"],
    )
    def test_anything_else_is_a_401(
        self, hub: TestClient, installed: Path, path: str, headers: dict[str, str]
    ) -> None:
        response = hub.get(path, headers=headers)

        assert response.status_code == HTTPStatus.UNAUTHORIZED
        assert response.headers["www-authenticate"] == "X-API-Key"

    @pytest.mark.parametrize("path", ROUTES)
    def test_a_missing_key_is_a_401_before_it_is_a_404(self, hub: TestClient, path: str) -> None:
        assert hub.get(path).status_code == HTTPStatus.UNAUTHORIZED

    def test_the_sensor_reads_beside_it_still_take_the_relay_key(
        self, hub: TestClient, installed: Path
    ) -> None:
        assert hub.get("/v1/sensors", headers=RELAY_HEADERS).status_code == HTTPStatus.OK
        assert hub.get("/v1/sensors", headers=SENSOR_HEADERS).status_code == (
            HTTPStatus.UNAUTHORIZED
        )


class TestInstalledFirmwareIsOffered:
    def test_its_description_is_what_the_sensor_compares(
        self, hub: TestClient, installed: Path
    ) -> None:
        response = hub.get("/v1/sensors/firmware", headers=SENSOR_HEADERS)

        assert response.status_code == HTTPStatus.OK
        assert response.json() == {
            "version": "0.2.0",
            "project": "pihome-sensor-node",
            "sha256": sha256(installed),
            "size": installed.stat().st_size,
        }
        assert re.fullmatch(r"[0-9a-f]{64}", response.json()["sha256"])

    def test_it_streams_as_octets_with_its_length(self, hub: TestClient, installed: Path) -> None:
        response = hub.get("/v1/sensors/firmware.bin", headers=SENSOR_HEADERS)

        assert response.status_code == HTTPStatus.OK
        assert response.headers["content-type"] == FIRMWARE_MEDIA_TYPE
        assert response.headers["content-length"] == str(installed.stat().st_size)
        assert response.headers["cache-control"] == "no-cache"
        assert response.content == installed.read_bytes()

    def test_a_replaced_image_is_described_as_the_new_one(
        self, hub: TestClient, tmp_path: Path, installed: Path
    ) -> None:
        install_firmware(write_image(tmp_path / "next.bin", esp_image("0.3.0")), installed)

        found = hub.get("/v1/sensors/firmware", headers=SENSOR_HEADERS).json()
        assert (found["version"], found["sha256"]) == ("0.3.0", sha256(installed))
        assert hub.get("/v1/sensors/firmware.bin", headers=SENSOR_HEADERS).content == (
            installed.read_bytes()
        )

    def test_an_unchanged_file_is_not_hashed_again(
        self, installed: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        firmware = SensorFirmware(installed)
        first = firmware.describe()
        monkeypatch.setattr(hashlib, "sha256", lambda: pytest.fail("hashed a second time"))

        assert firmware.describe() == first


class TestTheAdminCommand:
    def run(self, firmware_path: Path, *argv: str) -> int:
        return main(["firmware", "--path", str(firmware_path), *argv])

    def test_install_show_and_remove(
        self, tmp_path: Path, firmware_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        release = write_image(tmp_path / "pihome-sensor-node-0.2.0.bin")

        assert self.run(firmware_path, "install", str(release)) == 0
        assert firmware_path.read_bytes() == release.read_bytes()
        out = capsys.readouterr().out
        assert sha256(release) in out
        assert "pihome-sensor-node 0.2.0" in out

        assert self.run(firmware_path, "show") == 0
        assert sha256(release) in capsys.readouterr().out

        assert self.run(firmware_path, "remove") == 0
        assert not firmware_path.exists()
        assert self.run(firmware_path, "show") == 0
        assert "no firmware offered" in capsys.readouterr().out

    def test_a_file_that_is_not_firmware_is_one_line_and_a_failure(
        self, tmp_path: Path, firmware_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        wrong = tmp_path / "notes.txt"
        wrong.write_text("not firmware")

        assert self.run(firmware_path, "install", str(wrong)) == 1

        error = capsys.readouterr().err
        assert "is not an ESP32 app image" in error
        assert "Traceback" not in error
        assert not firmware_path.exists()

    def test_it_defaults_to_the_state_directory(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("PIHOME_SENSOR_FIRMWARE_PATH", raising=False)
        monkeypatch.setenv("STATE_DIRECTORY", str(tmp_path / "state"))

        assert main(["firmware", "install", str(write_image(tmp_path / "x.bin"))]) == 0
        assert (tmp_path / "state" / "sensor-firmware.bin").is_file()

    @pytest.mark.skipif(
        os.geteuid() == 0, reason="needs a state directory that does not belong to root"
    )
    def test_root_is_refused_and_told_which_account_to_use(
        self,
        tmp_path: Path,
        firmware_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        firmware_path.parent.mkdir(parents=True)
        monkeypatch.setattr(os, "geteuid", lambda: 0)

        assert self.run(firmware_path, "install", str(write_image(tmp_path / "x.bin"))) == 1

        error = capsys.readouterr().err
        assert "only root can replace" in error
        assert "sudo -u" in error
        assert not firmware_path.exists()
