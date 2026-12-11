"""The hub updating itself from release tags, against real git repositories.

Each test builds a bare "GitHub", a checkout of it standing in for /opt/pihome-hub,
and a developer's clone that tags releases. git is the real thing; pip, systemd and
the health probe are a fake host that records what it was asked to do. The fake's
"install" copies the checkout's VERSION file into the virtualenv, so the virtualenv
always says which release it holds, and a rollback can be seen to restore it. Its
"restart" stands in for a migration: it stamps the database with that release.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from pihome_hub import self_update
from pihome_hub.admin import main
from pihome_hub.self_update import (
    Outcome,
    SystemdHost,
    UpdateError,
    latest_release,
    lockfile_for,
    update,
)


def git(cwd: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    )
    return done.stdout.strip()


class FakeHost:
    def __init__(self, database: Path) -> None:
        self.database = database
        self.active = True
        self.health: list[bool] = [True]
        self.install_fails = False
        self.stop_fails = False
        self.calls: list[str] = []
        #: The database as each started release found it.
        self.found: list[str] = []
        self.venv: Path | None = None

    def install(self, root: Path, venv: Path) -> None:
        self.calls.append("install")
        self.venv = venv
        (venv / "VERSION").write_text((root / "VERSION").read_text())
        if self.install_fails:
            raise subprocess.CalledProcessError(1, ["pip"], stderr="ERROR: hash mismatch")

    def is_active(self, unit: str) -> bool:
        return self.active

    def stop(self, unit: str) -> None:
        self.calls.append(f"stop {unit}")
        if self.stop_fails:
            raise subprocess.CalledProcessError(1, ["systemctl"], stderr="Failed to stop")

    def restart(self, unit: str) -> None:
        self.calls.append(f"restart {unit}")
        assert self.venv is not None
        self.found.append(self.database.read_text())
        self.database.write_text((self.venv / "VERSION").read_text())

    def healthy(self, url: str) -> bool:
        self.calls.append("health")
        return self.health.pop(0) if len(self.health) > 1 else self.health[0]


class Repos:
    def __init__(self, base: Path) -> None:
        self.origin = base / "origin.git"
        self.dev = base / "dev"
        self.root = base / "opt"
        subprocess.run(
            ["git", "init", "--quiet", "--bare", "-b", "main", str(self.origin)], check=True
        )
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.dev)], check=True)
        self.commit("0.1.0")
        git(self.dev, "push", "--quiet", "origin", "HEAD:main")
        subprocess.run(["git", "clone", "--quiet", str(self.origin), str(self.root)], check=True)
        self.venv.mkdir()
        (self.venv / "VERSION").write_text("0.1.0")
        self.state = base / "state"
        self.state.mkdir(mode=0o700)
        self.database.write_text("0.1.0")
        self.database.chmod(0o600)

    @property
    def database(self) -> Path:
        return self.state / "hub.db"

    def saved(self) -> list[str]:
        return sorted(p.name for p in self.state.iterdir() if ".before-update" in p.name)

    @property
    def venv(self) -> Path:
        return self.root / ".venv"

    def commit(self, version: str) -> str:
        (self.dev / "VERSION").write_text(version)
        git(self.dev, "add", "VERSION")
        git(self.dev, "commit", "--quiet", "-m", f"release {version}")
        return git(self.dev, "rev-parse", "HEAD")

    def release(self, version: str, *, branch: str = "main") -> str:
        sha = self.commit(version)
        git(self.dev, "tag", "-a", f"v{version}", "-m", version)
        git(self.dev, "push", "--quiet", "origin", f"HEAD:{branch}", f"v{version}")
        return sha

    def head(self) -> str:
        return git(self.root, "rev-parse", "HEAD")

    def installed(self) -> str:
        return (self.venv / "VERSION").read_text()

    def leftovers(self) -> list[str]:
        return sorted(p.name for p in self.root.iterdir() if p.name.startswith(".venv."))


@pytest.fixture(autouse=True)
def isolated_git(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for role in ("AUTHOR", "COMMITTER"):
        monkeypatch.setenv(f"GIT_{role}_NAME", "Test")
        monkeypatch.setenv(f"GIT_{role}_EMAIL", "test@example.invalid")


@pytest.fixture
def repos(tmp_path: Path) -> Repos:
    return Repos(tmp_path)


@pytest.fixture
def host(repos: Repos) -> FakeHost:
    return FakeHost(repos.database)


class TestNothingToDo:
    def test_without_a_release_nothing_happens(self, repos: Repos, host: FakeHost) -> None:
        before = repos.head()

        result = update(repos.root, host=host, database=repos.database)

        assert result.outcome is Outcome.NO_RELEASE
        assert host.calls == []
        assert repos.head() == before

    def test_the_release_already_checked_out_is_current(self, repos: Repos, host: FakeHost) -> None:
        repos.release("0.2.0")
        update(repos.root, host=host, database=repos.database)
        host.calls.clear()

        result = update(repos.root, host=host, database=repos.database)

        assert (result.outcome, result.tag) == (Outcome.CURRENT, "v0.2.0")
        assert host.calls == []

    def test_a_checkout_past_the_latest_release_is_not_moved_back(
        self, repos: Repos, host: FakeHost
    ) -> None:
        repos.release("0.2.0")
        repos.commit("0.3.0-dev")
        git(repos.dev, "push", "--quiet", "origin", "HEAD:main")
        git(repos.root, "pull", "--quiet", "--ff-only", "origin", "main")
        ahead = repos.head()

        assert update(repos.root, host=host, database=repos.database).outcome is Outcome.CURRENT
        assert repos.head() == ahead

    def test_a_tag_that_is_not_on_main_is_not_a_release(self, repos: Repos, host: FakeHost) -> None:
        repos.release("9.9.9", branch="experiment")

        assert update(repos.root, host=host, database=repos.database).outcome is Outcome.NO_RELEASE
        assert host.calls == []

    def test_a_stopped_hub_is_neither_updated_nor_started(
        self, repos: Repos, host: FakeHost
    ) -> None:
        repos.release("0.2.0")
        host.active = False
        before = repos.head()

        assert (
            update(repos.root, host=host, database=repos.database).outcome
            is Outcome.HUB_NOT_RUNNING
        )
        assert host.calls == []
        assert (repos.head(), repos.installed()) == (before, "0.1.0")


class TestUpdating:
    def test_the_latest_release_is_installed_and_restarted(
        self, repos: Repos, host: FakeHost
    ) -> None:
        before = repos.head()
        released = repos.release("0.2.0")

        result = update(repos.root, host=host, database=repos.database)

        assert (result.outcome, result.tag, result.previous) == (
            Outcome.INSTALLED,
            "v0.2.0",
            before,
        )
        assert repos.head() == released
        assert repos.installed() == "0.2.0"
        assert host.calls == [
            "install",
            "stop pihome-hub.service",
            "restart pihome-hub.service",
            "health",
        ]
        assert repos.leftovers() == []
        assert repos.saved() == []
        assert repos.database.read_text() == "0.2.0"

    def test_versions_are_compared_as_numbers(self, repos: Repos) -> None:
        repos.release("0.9.0")
        repos.release("0.10.0")
        git(repos.root, "fetch", "--quiet", "--tags", "origin", "+main:refs/remotes/origin/main")

        assert latest_release(repos.root) == "v0.10.0"


class TestWhatGitRefuses:
    """git names every object by its hash: this is the checksum, checked by git."""

    def test_a_malformed_object_is_refused_and_nothing_changes(
        self, repos: Repos, host: FakeHost
    ) -> None:
        tree = git(repos.dev, "rev-parse", "HEAD^{tree}")
        parent = git(repos.dev, "rev-parse", "HEAD")
        bad = (
            f"tree {tree}\nparent {parent}\n"
            "author Test <test@example.invalid> not-a-date\n"
            "committer Test <test@example.invalid> 0 +0000\n\nforged\n"
        )
        forged = subprocess.run(
            [
                "git",
                "-C",
                str(repos.origin),
                "hash-object",
                "-t",
                "commit",
                "--literally",
                "-w",
                "--stdin",
            ],
            input=bad,
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()
        git(repos.origin, "update-ref", "refs/heads/main", forged)
        git(repos.origin, "tag", "v0.2.0", forged)
        before = repos.head()

        with pytest.raises(UpdateError, match=r"git fetch failed: .*(?i:date)"):
            update(repos.root, host=host, database=repos.database)

        assert host.calls == []
        assert (repos.head(), repos.installed()) == (before, "0.1.0")

    def test_a_release_tag_moved_after_it_was_fetched_is_refused(
        self, repos: Repos, host: FakeHost
    ) -> None:
        repos.release("0.2.0")
        update(repos.root, host=host, database=repos.database)
        installed = repos.head()
        host.calls.clear()
        repos.commit("0.2.0-but-different")
        git(repos.dev, "tag", "--force", "-a", "v0.2.0", "-m", "moved")
        git(repos.dev, "push", "--quiet", "--force", "origin", "HEAD:main", "v0.2.0")

        with pytest.raises(UpdateError, match=r"git fetch failed: .*would clobber existing tag"):
            update(repos.root, host=host, database=repos.database)

        assert host.calls == []
        assert repos.head() == installed

    def test_local_changes_are_not_thrown_away(self, repos: Repos, host: FakeHost) -> None:
        repos.release("0.2.0")
        (repos.root / "VERSION").write_text("edited on the Pi")

        with pytest.raises(UpdateError, match="local changes"):
            update(repos.root, host=host, database=repos.database)

        assert (repos.root / "VERSION").read_text() == "edited on the Pi"


class TestRollingBack:
    def test_a_release_that_fails_its_health_check_is_rolled_back(
        self, repos: Repos, host: FakeHost
    ) -> None:
        before = repos.head()
        repos.release("0.2.0")
        host.health = [False, True]

        with pytest.raises(UpdateError, match=r"v0\.2\.0 failed its health check.*healthy again"):
            update(repos.root, host=host, database=repos.database)

        assert repos.head() == before
        assert repos.installed() == "0.1.0"
        assert host.calls == [
            "install",
            "stop pihome-hub.service",
            "restart pihome-hub.service",
            "health",
            "stop pihome-hub.service",
            "restart pihome-hub.service",
            "health",
        ]
        assert repos.leftovers() == []

    def test_a_rollback_puts_the_database_back_as_the_old_release_left_it(
        self, repos: Repos, host: FakeHost
    ) -> None:
        repos.release("0.2.0")
        host.health = [False, True]

        with pytest.raises(UpdateError, match="rolled back"):
            update(repos.root, host=host, database=repos.database)

        assert host.found == ["0.1.0", "0.1.0"]
        assert repos.database.stat().st_mode & 0o777 == 0o600
        assert repos.saved() == []

    def test_a_rollback_drops_the_new_releases_log_and_keeps_the_old_one(
        self, repos: Repos, host: FakeHost
    ) -> None:
        repos.release("0.2.0")
        host.health = [False, True]
        wal, shm = repos.state / "hub.db-wal", repos.state / "hub.db-shm"
        wal.write_text("0.1.0 log")
        found: list[tuple[str, bool]] = []
        restart = host.restart

        def leave_a_log(unit: str) -> None:
            found.append((wal.read_text(), shm.exists()))
            restart(unit)
            wal.write_text("0.2.0 log")
            shm.write_text("0.2.0")

        host.restart = leave_a_log  # type: ignore[method-assign]

        with pytest.raises(UpdateError, match="rolled back"):
            update(repos.root, host=host, database=repos.database)

        assert found == [("0.1.0 log", False), ("0.1.0 log", False)]
        assert repos.saved() == []

    def test_a_hub_that_cannot_be_stopped_is_left_on_the_old_release(
        self, repos: Repos, host: FakeHost
    ) -> None:
        before = repos.head()
        repos.release("0.2.0")
        host.stop_fails = True

        with pytest.raises(UpdateError, match=r"could not stop the hub.*not started.*healthy"):
            update(repos.root, host=host, database=repos.database)

        assert (repos.head(), repos.installed()) == (before, "0.1.0")
        assert repos.database.read_text() == "0.1.0"
        assert repos.leftovers() == []

    def test_a_database_that_cannot_be_copied_is_never_started_on(
        self, repos: Repos, host: FakeHost, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        before = repos.head()
        repos.release("0.2.0")

        def full(database: Path, copy: Path) -> None:
            copy.write_text("half")
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(self_update, "_copy_database", full)

        with pytest.raises(UpdateError, match=r"could not copy the database.*not started.*space"):
            update(repos.root, host=host, database=repos.database)

        assert (repos.head(), repos.installed()) == (before, "0.1.0")
        assert host.found == ["0.1.0"]
        assert repos.saved() == []

    @pytest.mark.skipif(os.geteuid() == 0, reason="root reads any directory")
    def test_a_database_out_of_reach_is_refused_before_anything_changes(
        self, repos: Repos, host: FakeHost
    ) -> None:
        before = repos.head()
        repos.release("0.2.0")
        repos.state.chmod(0)
        try:
            with pytest.raises(UpdateError, match=r"install\.sh"):
                update(repos.root, host=host, database=repos.database)
        finally:
            repos.state.chmod(0o700)

        assert host.calls == []
        assert repos.head() == before

    def test_a_database_that_is_not_there_is_a_wrong_path_and_refused(
        self, repos: Repos, host: FakeHost
    ) -> None:
        before = repos.head()
        repos.release("0.2.0")

        with pytest.raises(UpdateError, match="--database"):
            update(repos.root, host=host, database=repos.state / "elsewhere.db")

        assert host.calls == []
        assert repos.head() == before

    def test_a_database_that_cannot_be_put_back_is_left_to_the_operator(
        self, repos: Repos, host: FakeHost
    ) -> None:
        repos.release("0.2.0")
        host.health = [False]
        stop = host.stop

        def stop_once(unit: str) -> None:
            host.stop_fails = "stop pihome-hub.service" in host.calls
            stop(unit)

        host.stop = stop_once  # type: ignore[method-assign]

        with pytest.raises(UpdateError, match=r"hub is stopped; restore .*hub\.db from"):
            update(repos.root, host=host, database=repos.database)

        assert host.calls[-1] == "stop pihome-hub.service"
        assert repos.saved() == ["hub.db.before-update"]

    def test_a_rollback_that_is_still_unhealthy_says_so(self, repos: Repos, host: FakeHost) -> None:
        repos.release("0.2.0")
        host.health = [False]

        with pytest.raises(UpdateError, match="still fails the check"):
            update(repos.root, host=host, database=repos.database)

        assert repos.installed() == "0.1.0"

    def test_a_failed_install_is_undone_without_a_restart(
        self, repos: Repos, host: FakeHost
    ) -> None:
        before = repos.head()
        repos.release("0.2.0")
        host.install_fails = True

        with pytest.raises(UpdateError, match=r"could not install v0\.2\.0.*hash mismatch"):
            update(repos.root, host=host, database=repos.database)

        assert host.calls == ["install"]
        assert (repos.head(), repos.installed()) == (before, "0.1.0")
        assert repos.leftovers() == []

    def test_the_next_run_tries_again(self, repos: Repos, host: FakeHost) -> None:
        repos.release("0.2.0")
        host.health = [False, True]
        with pytest.raises(UpdateError):
            update(repos.root, host=host, database=repos.database)

        host.health = [True]
        assert update(repos.root, host=host, database=repos.database).outcome is Outcome.INSTALLED
        assert repos.installed() == "0.2.0"


class TestTheLockfile:
    def test_a_hub_with_the_hardware_extra_keeps_it(self, tmp_path: Path) -> None:
        venv = tmp_path / ".venv"
        (venv / "lib/python3.11/site-packages/gpiozero-2.0.1.dist-info").mkdir(parents=True)

        assert lockfile_for(tmp_path, venv) == tmp_path / "requirements" / "rpi.txt"

    def test_a_hub_without_it_gets_the_base_lock(self, tmp_path: Path) -> None:
        assert lockfile_for(tmp_path, tmp_path / ".venv").name == "base.txt"


class _Health(BaseHTTPRequestHandler):
    body = b'{"status": "ok"}'

    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(self.body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002 - the base's name
        return


@pytest.fixture
def health_url() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Health)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_port}/health"
    server.shutdown()
    server.server_close()


class TestTheHealthProbe:
    def test_a_hub_that_keeps_answering_is_healthy(self, health_url: str) -> None:
        assert SystemdHost(timeout=5, settle=2, interval=0.01).healthy(health_url)

    def test_a_hub_that_does_not_answer_is_not(self) -> None:
        dead = "http://127.0.0.1:9/health"
        assert not SystemdHost(timeout=0.2, settle=2, interval=0.01).healthy(dead)


class TestTheCommand:
    def test_it_reports_what_it_did(
        self,
        repos: Repos,
        host: FakeHost,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr("pihome_hub.self_update.SystemdHost", lambda: host)
        repos.release("0.2.0")

        assert (
            main(["hub", "update", "--root", str(repos.root), "--database", str(repos.database)])
            == 0
        )
        assert "updated to v0.2.0" in capsys.readouterr().out

        assert (
            main(["hub", "update", "--root", str(repos.root), "--database", str(repos.database)])
            == 0
        )
        assert "v0.2.0 is the latest release, and already installed" in capsys.readouterr().out

    def test_a_rollback_exits_non_zero_so_the_unit_fails(
        self,
        repos: Repos,
        host: FakeHost,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        monkeypatch.setattr("pihome_hub.self_update.SystemdHost", lambda: host)
        repos.release("0.2.0")
        host.health = [False, True]

        assert (
            main(["hub", "update", "--root", str(repos.root), "--database", str(repos.database)])
            == 1
        )
        assert "rolled back" in capsys.readouterr().err

    def test_a_directory_that_is_no_checkout_is_refused(
        self, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert main(["hub", "update", "--root", str(tmp_path)]) == 1
        assert "not a checkout" in capsys.readouterr().err
