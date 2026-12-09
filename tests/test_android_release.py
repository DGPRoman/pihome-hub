"""The app's version, read from its manifest, and fetching the latest release."""

from __future__ import annotations

import hashlib
import zipfile
from collections.abc import Callable
from http import HTTPStatus
from pathlib import Path

import httpx2
import pytest

from pihome_hub.admin import main
from pihome_hub.android import AndroidApp, install_apk
from pihome_hub.android_release import Outcome, ReleaseError, update
from pihome_hub.apk_manifest import ManifestError, read_version
from tests.binary_manifest import manifest

LATEST = "https://api.github.com/repos/DGPRoman/pihome-android/releases/latest"
DOWNLOADS = "https://github.com/DGPRoman/pihome-android/releases/download"


def make_apk(path: Path, code: int = 4000, name: str = "0.4.0") -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("AndroidManifest.xml", manifest(code, name))
        archive.writestr("classes.dex", f"dex {name}".encode())
    return path


class TestTheManifest:
    @pytest.mark.parametrize("utf8", [True, False])
    @pytest.mark.parametrize("resource_map", [True, False])
    def test_the_version_is_read(self, *, utf8: bool, resource_map: bool) -> None:
        version = read_version(manifest(4000, "0.4.0", utf8=utf8, resource_map=resource_map))
        assert (version.code, version.name) == (4000, "0.4.0")

    def test_a_manifest_without_a_version_has_none(self) -> None:
        version = read_version(manifest(None, None))
        assert (version.code, version.name) == (None, None)

    @pytest.mark.parametrize("data", [b"", b"\x03\x00\x08\x00", b"<manifest/>", manifest()[:40]])
    def test_anything_else_is_refused(self, data: bytes) -> None:
        with pytest.raises(ManifestError):
            read_version(data)

    def test_an_installed_apk_is_described_with_its_version(self, tmp_path: Path) -> None:
        found = install_apk(make_apk(tmp_path / "release.apk"), tmp_path / "pihome.apk")
        assert (found.version_code, found.version_name) == (4000, "0.4.0")


class FakeGitHub:
    """GitHub's releases API and downloads, for one release."""

    def __init__(self, apk: Path, tag: str = "v0.5.0") -> None:
        self.tag = tag
        self.apk = apk.read_bytes()
        self.checksum = f"{hashlib.sha256(self.apk).hexdigest()}  pihome.apk\n"
        self.requested: list[str] = []
        self.status = HTTPStatus.OK

    @property
    def apk_name(self) -> str:
        return f"pihome-{self.tag.removeprefix('v')}.apk"

    def handle(self, request: httpx2.Request) -> httpx2.Response:
        url = str(request.url)
        self.requested.append(url)
        if self.status != HTTPStatus.OK:
            return httpx2.Response(self.status)
        if url == LATEST:
            base = f"{DOWNLOADS}/{self.tag}/{self.apk_name}"
            assets = [
                {"name": self.apk_name, "browser_download_url": base},
                {"name": f"{self.apk_name}.sha256", "browser_download_url": f"{base}.sha256"},
            ]
            return httpx2.Response(200, json={"tag_name": self.tag, "assets": assets})
        if url.endswith(".sha256"):
            return httpx2.Response(200, text=self.checksum)
        if url.endswith(".apk"):
            return httpx2.Response(200, content=self.apk)
        return httpx2.Response(404)

    def client_factory(self) -> Callable[[], httpx2.Client]:
        return lambda: httpx2.Client(transport=httpx2.MockTransport(self.handle))


@pytest.fixture
def target(tmp_path: Path) -> Path:
    return tmp_path / "state" / "pihome.apk"


class TestUpdating:
    def test_the_latest_release_is_installed(self, tmp_path: Path, target: Path) -> None:
        github = FakeGitHub(make_apk(tmp_path / "new.apk", 5000, "0.5.0"))

        result = update(target, client_factory=github.client_factory())

        assert result.outcome is Outcome.INSTALLED
        assert result.app.version_name == "0.5.0"
        assert target.read_bytes() == github.apk
        assert [p.name for p in target.parent.iterdir()] == ["pihome.apk"]

    def test_the_release_already_offered_is_not_downloaded_again(
        self, tmp_path: Path, target: Path
    ) -> None:
        install_apk(make_apk(tmp_path / "old.apk", 5000, "0.5.0"), target)
        github = FakeGitHub(make_apk(tmp_path / "new.apk", 5000, "0.5.0"))

        result = update(target, client_factory=github.client_factory())

        assert result.outcome is Outcome.CURRENT
        assert github.requested == [LATEST]

    def test_a_download_that_fails_its_checksum_is_not_installed(
        self, tmp_path: Path, target: Path
    ) -> None:
        install_apk(make_apk(tmp_path / "old.apk"), target)
        before = target.read_bytes()
        github = FakeGitHub(make_apk(tmp_path / "new.apk", 5000, "0.5.0"))
        github.checksum = "0" * 64

        with pytest.raises(ReleaseError, match="does not match its published SHA-256"):
            update(target, client_factory=github.client_factory())

        assert target.read_bytes() == before
        assert [p.name for p in target.parent.iterdir()] == ["pihome.apk"]

    def test_an_older_release_does_not_replace_a_newer_app(
        self, tmp_path: Path, target: Path
    ) -> None:
        install_apk(make_apk(tmp_path / "newer.apk", 6000, "0.6.0"), target)
        github = FakeGitHub(make_apk(tmp_path / "older.apk", 5000, "0.5.0"))

        with pytest.raises(ReleaseError, match="older"):
            update(target, client_factory=github.client_factory())

        assert AndroidApp(target).describe().version_name == "0.6.0"  # type: ignore[union-attr]

    def test_github_failing_is_one_error(self, tmp_path: Path, target: Path) -> None:
        github = FakeGitHub(make_apk(tmp_path / "new.apk"))
        github.status = HTTPStatus.SERVICE_UNAVAILABLE

        with pytest.raises(ReleaseError, match="could not fetch"):
            update(target, client_factory=github.client_factory())

    def test_a_release_without_a_checksum_is_refused(self, tmp_path: Path, target: Path) -> None:
        def handle(request: httpx2.Request) -> httpx2.Response:
            asset = {"name": "pihome-0.5.0.apk", "browser_download_url": f"{DOWNLOADS}/x.apk"}
            return httpx2.Response(200, json={"tag_name": "v0.5.0", "assets": [asset]})

        with pytest.raises(ReleaseError, match="cannot be checked"):
            update(
                target,
                client_factory=lambda: httpx2.Client(transport=httpx2.MockTransport(handle)),
            )
        assert not target.exists()


class TestTheAdminCommand:
    def test_update_reports_what_it_did(
        self,
        tmp_path: Path,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        github = FakeGitHub(make_apk(tmp_path / "new.apk", 5000, "0.5.0"))
        monkeypatch.setattr("pihome_hub.android_release._client", github.client_factory())

        assert main(["app", "--path", str(target), "update"]) == 0
        assert "installed v0.5.0" in capsys.readouterr().out
        assert main(["app", "--path", str(target), "update"]) == 0
        assert "already offered" in capsys.readouterr().out

    def test_a_failure_is_one_line(
        self,
        tmp_path: Path,
        target: Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        github = FakeGitHub(make_apk(tmp_path / "new.apk"))
        github.status = HTTPStatus.NOT_FOUND
        monkeypatch.setattr("pihome_hub.android_release._client", github.client_factory())

        assert main(["app", "--path", str(target), "update"]) == 1
        error = capsys.readouterr().err
        assert "could not fetch" in error
        assert "Traceback" not in error
