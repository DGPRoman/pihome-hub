"""Fetching the sensor-node's latest firmware release for the hub to offer."""

from __future__ import annotations

import hashlib
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path
from typing import Any

import httpx2
import pytest

from pihome_hub.admin import main
from pihome_hub.releases import Outcome, ReleaseError
from pihome_hub.sensor_firmware import NotFirmwareError, SensorFirmware, install_firmware
from pihome_hub.sensor_firmware_release import update
from tests.esp_image import esp_image, write_image

LATEST = "https://api.github.com/repos/DGPRoman/pihome-sensor-node/releases/latest"
DOWNLOADS = "https://github.com/DGPRoman/pihome-sensor-node/releases/download"


class FakeGitHub:
    """GitHub's releases API and downloads, for one firmware release."""

    def __init__(self, image: bytes, tag: str = "v0.3.0") -> None:
        self.tag = tag
        self.image = image
        self.checksum = f"{hashlib.sha256(image).hexdigest()}  {self.asset_name}\n"
        self.extra_assets: list[str] = []
        self.requested: list[str] = []
        self.status = HTTPStatus.OK

    @property
    def asset_name(self) -> str:
        return f"pihome-sensor-node-{self.tag.removeprefix('v')}.bin"

    def assets(self) -> list[dict[str, Any]]:
        names = [self.asset_name, f"{self.asset_name}.sha256", *self.extra_assets]
        return [
            {"name": name, "browser_download_url": f"{DOWNLOADS}/{self.tag}/{name}"}
            for name in names
        ]

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        self.requested.append(url)
        if self.status != HTTPStatus.OK:
            return httpx2.Response(self.status)
        if url == LATEST:
            return httpx2.Response(200, json={"tag_name": self.tag, "assets": self.assets()})
        if url.endswith(".sha256"):
            return httpx2.Response(200, text=self.checksum)
        if url.endswith(".bin"):
            return httpx2.Response(200, content=self.image)
        return httpx2.Response(404)

    def client_factory(self) -> Callable[[], httpx2.Client]:
        return lambda: httpx2.Client(transport=httpx2.MockTransport(self.handle))


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "state" / "sensor-firmware.bin"


def offer(tmp_path: Path, target: Path, version: str) -> None:
    install_firmware(write_image(tmp_path / "offered.bin", esp_image(version)), target)


class TestUpdating:
    def test_the_latest_release_is_installed(self, target: Path) -> None:
        github = FakeGitHub(esp_image("0.3.0"))

        result = update(target, client_factory=github.client_factory())

        assert result.outcome is Outcome.INSTALLED
        assert (result.file.version, result.file.project) == ("0.3.0", "pihome-sensor-node")
        assert target.read_bytes() == github.image
        assert [p.name for p in target.parent.iterdir()] == ["sensor-firmware.bin"]

    def test_a_newer_release_replaces_an_older_one(self, tmp_path: Path, target: Path) -> None:
        offer(tmp_path, target, "0.2.9")
        github = FakeGitHub(esp_image("0.10.0"), tag="v0.10.0")

        assert update(target, client_factory=github.client_factory()).outcome is Outcome.INSTALLED
        assert SensorFirmware(target).describe().version == "0.10.0"  # type: ignore[union-attr]

    @pytest.mark.parametrize("offered", ["0.3.0", "v0.3.0"])
    def test_the_release_already_offered_is_not_downloaded_again(
        self, tmp_path: Path, target: Path, offered: str
    ) -> None:
        offer(tmp_path, target, offered)
        github = FakeGitHub(esp_image("0.3.0"))

        result = update(target, client_factory=github.client_factory())

        assert result.outcome is Outcome.CURRENT
        assert github.requested == [LATEST]

    def test_an_older_release_does_not_replace_newer_firmware(
        self, tmp_path: Path, target: Path
    ) -> None:
        offer(tmp_path, target, "0.10.0")
        github = FakeGitHub(esp_image("0.9.0"), tag="v0.9.0")

        with pytest.raises(ReleaseError, match=r"older than the 0\.10\.0"):
            update(target, client_factory=github.client_factory())

        assert SensorFirmware(target).describe().version == "0.10.0"  # type: ignore[union-attr]

    def test_a_release_without_a_comparable_version_is_refused_over_one_with(
        self, tmp_path: Path, target: Path
    ) -> None:
        offer(tmp_path, target, "0.2.0")
        github = FakeGitHub(esp_image("nightly"))

        with pytest.raises(ReleaseError, match=r"not MAJOR\.MINOR\.PATCH"):
            update(target, client_factory=github.client_factory())

    def test_a_download_that_fails_its_checksum_is_not_installed(
        self, tmp_path: Path, target: Path
    ) -> None:
        offer(tmp_path, target, "0.2.0")
        before = target.read_bytes()
        github = FakeGitHub(esp_image("0.3.0"))
        github.checksum = "0" * 64

        with pytest.raises(ReleaseError, match="does not match its published SHA-256"):
            update(target, client_factory=github.client_factory())

        assert target.read_bytes() == before
        assert [p.name for p in target.parent.iterdir()] == ["sensor-firmware.bin"]

    def test_a_release_that_is_not_the_sensors_firmware_is_refused(self, target: Path) -> None:
        github = FakeGitHub(esp_image("0.3.0", project="esp32-internet-radio"))

        with pytest.raises(NotFirmwareError, match="not 'pihome-sensor-node'"):
            update(target, client_factory=github.client_factory())

        assert not target.exists()
        assert not any(target.parent.iterdir())

    def test_a_release_with_two_images_is_refused(self, target: Path) -> None:
        github = FakeGitHub(esp_image("0.3.0"))
        github.extra_assets = ["pihome-sensor-node-0.3.0-debug.bin"]

        with pytest.raises(ReleaseError, match="no single firmware image"):
            update(target, client_factory=github.client_factory())

    def test_other_assets_beside_the_image_are_ignored(self, target: Path) -> None:
        github = FakeGitHub(esp_image("0.3.0"))
        github.extra_assets = ["bootloader.bin", "partition-table.bin", "pihome-sensor-node.elf"]

        assert update(target, client_factory=github.client_factory()).outcome is Outcome.INSTALLED

    def test_a_release_without_a_checksum_is_refused(self, target: Path) -> None:
        def handle(request: httpx2.Request) -> httpx2.Response:
            name = "pihome-sensor-node-0.3.0.bin"
            asset = {"name": name, "browser_download_url": f"{DOWNLOADS}/v0.3.0/{name}"}
            return httpx2.Response(200, json={"tag_name": "v0.3.0", "assets": [asset]})

        with pytest.raises(ReleaseError, match="cannot be checked"):
            update(
                target,
                client_factory=lambda: httpx2.Client(transport=httpx2.MockTransport(handle)),
            )
        assert not target.exists()

    def test_github_failing_is_one_error(self, target: Path) -> None:
        github = FakeGitHub(esp_image("0.3.0"))
        github.status = HTTPStatus.SERVICE_UNAVAILABLE

        with pytest.raises(ReleaseError, match="could not fetch"):
            update(target, client_factory=github.client_factory())


class TestTheAdminCommand:
    def test_update_reports_what_it_did(
        self,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        github = FakeGitHub(esp_image("0.3.0"))
        monkeypatch.setattr("pihome_hub.sensor_firmware_release._client", github.client_factory())

        assert main(["firmware", "--path", str(target), "update"]) == 0
        assert "installed v0.3.0" in capsys.readouterr().out
        assert main(["firmware", "--path", str(target), "update"]) == 0
        assert "already offered" in capsys.readouterr().out

    def test_a_failure_is_one_line(
        self,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        github = FakeGitHub(esp_image("0.3.0"))
        github.status = HTTPStatus.NOT_FOUND
        monkeypatch.setattr("pihome_hub.sensor_firmware_release._client", github.client_factory())

        assert main(["firmware", "--path", str(target), "update"]) == 1
        error = capsys.readouterr().err
        assert "could not fetch" in error
        assert "Traceback" not in error

    def test_the_repository_can_be_another(
        self,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        github = FakeGitHub(esp_image("0.3.0"))
        monkeypatch.setattr("pihome_hub.sensor_firmware_release._client", github.client_factory())

        assert main(["firmware", "--path", str(target), "update", "--repository", "a/fork"]) == 1
        assert github.requested == ["https://api.github.com/repos/a/fork/releases/latest"]
