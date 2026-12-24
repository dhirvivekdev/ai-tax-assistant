"""
tests/test_deploy_scripts.py

The backup and restore scripts guard the only copy of users' data, so their safety rules
are tested, not just hoped for. They call `docker compose ...`; here a fake `docker`
earlier on PATH plays the database: it prints a pretend dump, or fails when told to, and
logs every call. That way the tests check the scripts' own logic (atomic files, no
deletion after a failure, retention, refusing a restore nobody confirmed) without Docker.

The real thing is checked by running the restore drill on the server (deploy/RUNBOOK.md).
"""

from __future__ import annotations

import os
import shutil
import stat
import subprocess
import sys
import time
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
DEPLOY = ROOT / "deploy"


def _bash() -> str | None:
    if sys.platform == "win32":
        # Plain "bash" on Windows can be WSL's, which cannot see these paths. Git's works.
        for candidate in (r"C:\Program Files\Git\bin\bash.exe", r"C:\Program Files (x86)\Git\bin\bash.exe"):
            if Path(candidate).exists():
                return candidate
        return None
    return shutil.which("bash")


BASH = _bash()
pytestmark = pytest.mark.skipif(BASH is None, reason="needs bash")

FAKE_DOCKER = r"""#!/usr/bin/env bash
# A stand-in for `docker compose exec -T db <command>`.
echo "$*" >> "$FAKE_LOG"
case "$*" in
  *pg_dump*)
    [ "${FAKE_FAIL:-}" = "pg_dump" ] && { echo "pg_dump: connection refused" >&2; exit 1; }
    [ "${FAKE_FAIL:-}" = "empty" ] && exit 0
    printf 'PGDMP fake dump\n' ;;
  *"pg_restore --list"*)
    cat > /dev/null
    [ "${FAKE_FAIL:-}" = "unreadable" ] && { echo "pg_restore: not a valid archive" >&2; exit 1; } ;;
esac
exit 0
"""


@pytest.fixture
def env(tmp_path: Path) -> dict[str, str]:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "docker"
    fake.write_text(FAKE_DOCKER, newline="\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    backups = tmp_path / "backups"
    return {
        **os.environ,
        "PATH": f"{bin_dir}{os.pathsep}{os.environ.get('PATH', '')}",
        "HOME": str(tmp_path),
        "BACKUP_DIR": str(backups),
        "BACKUP_MIN_FREE_MB": "0",
        "FAKE_LOG": str(tmp_path / "docker-calls.log"),
    }


def _posix(path: Path) -> str:
    """Git Bash on Windows wants /c/Users/..., not C:\\Users\\..."""
    text = str(path)
    if sys.platform == "win32" and len(text) > 1 and text[1] == ":":
        text = "/" + text[0].lower() + text[2:].replace("\\", "/")
    return text


def run(script: str, *args: str, env: dict[str, str], stdin: str | None = None) -> subprocess.CompletedProcess:
    if sys.platform == "win32":
        # Bash reads PATH and the other paths in its own (POSIX) form.
        env = {**env, "PATH": ":".join(_posix(Path(p)) for p in env["PATH"].split(os.pathsep)[:1]) + ":/usr/bin:/bin",
               "HOME": _posix(Path(env["HOME"])), "BACKUP_DIR": _posix(Path(env["BACKUP_DIR"])),
               "FAKE_LOG": _posix(Path(env["FAKE_LOG"]))}
    return subprocess.run([BASH, _posix(DEPLOY / script), *args], env=env, input=stdin,
                          capture_output=True, text=True, timeout=60)


def dumps(env: dict[str, str]) -> list[Path]:
    return sorted(Path(env["BACKUP_DIR"]).glob("tax-*.dump"))


@pytest.mark.parametrize("script", ["backup.sh", "restore.sh", "deploy.sh", "setup-server.sh"])
def test_scripts_have_valid_syntax(script: str) -> None:
    result = subprocess.run([BASH, "-n", _posix(DEPLOY / script)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


def test_backup_writes_one_complete_dump(env: dict[str, str]) -> None:
    result = run("backup.sh", "manual", env=env)
    assert result.returncode == 0, result.stderr
    [dump] = dumps(env)
    assert dump.name.endswith("-manual.dump")
    assert dump.read_text().startswith("PGDMP")
    assert not list(Path(env["BACKUP_DIR"]).glob("*.partial"))
    assert (Path(env["BACKUP_DIR"]) / "last-success").exists()
    calls = Path(env["FAKE_LOG"]).read_text()
    assert "pg_dump" in calls and "pg_restore --list" in calls     # it checked the dump reads back
    if sys.platform != "win32":                                     # Windows has no Unix permissions
        assert stat.S_IMODE(dump.stat().st_mode) == 0o600
        assert stat.S_IMODE(Path(env["BACKUP_DIR"]).stat().st_mode) == 0o700


@pytest.mark.parametrize("failure", ["pg_dump", "empty", "unreadable"])
def test_a_failed_backup_leaves_no_file_and_says_so(env: dict[str, str], failure: str) -> None:
    result = run("backup.sh", env={**env, "FAKE_FAIL": failure})
    assert result.returncode != 0
    assert dumps(env) == []
    assert not list(Path(env["BACKUP_DIR"]).glob("*.partial"))
    assert not (Path(env["BACKUP_DIR"]) / "last-success").exists()


def _aged(env: dict[str, str], name: str, days: float) -> Path:
    path = Path(env["BACKUP_DIR"]) / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("PGDMP old")
    past = time.time() - days * 86400
    os.utime(path, (past, past))
    return path


def test_old_dumps_are_deleted_after_a_good_backup(env: dict[str, str]) -> None:
    old = _aged(env, "tax-20261101-023000-nightly.dump", 20)
    recent = _aged(env, "tax-20261220-023000-nightly.dump", 5)
    unrelated = _aged(env, "notes.txt", 60)
    assert run("backup.sh", "nightly", env=env).returncode == 0
    assert not old.exists()
    assert recent.exists() and unrelated.exists()


def test_old_dumps_are_kept_when_the_backup_fails(env: dict[str, str]) -> None:
    """If tonight's backup fails, last month's may be the only good copy left."""
    old = _aged(env, "tax-20261101-023000-nightly.dump", 20)
    assert run("backup.sh", "nightly", env={**env, "FAKE_FAIL": "pg_dump"}).returncode != 0
    assert old.exists()


def test_backup_refuses_a_strange_label(env: dict[str, str]) -> None:
    result = run("backup.sh", "../../etc", env=env)
    assert result.returncode == 2
    assert not Path(env["FAKE_LOG"]).exists()          # docker was never called


def test_backup_stops_when_the_disk_is_nearly_full(env: dict[str, str]) -> None:
    result = run("backup.sh", env={**env, "BACKUP_MIN_FREE_MB": "999999999"})
    assert result.returncode == 1 and "free" in result.stderr
    assert not Path(env["FAKE_LOG"]).exists()


def test_production_restore_needs_a_person_to_confirm(env: dict[str, str], tmp_path: Path) -> None:
    """Run from a script or cron (no keyboard) without --yes, it must change nothing."""
    dump = tmp_path / "tax.dump"
    dump.write_text("PGDMP")
    result = run("restore.sh", "production", _posix(dump), env=env, stdin="")
    assert result.returncode == 2 and "--yes" in result.stderr
    assert not Path(env["FAKE_LOG"]).exists()          # nothing was stopped, dropped or backed up


def test_restore_rejects_a_missing_file_and_bad_modes(env: dict[str, str]) -> None:
    assert run("restore.sh", "check", "/no/such.dump", env=env).returncode == 2
    assert run("restore.sh", "explode", "/no/such.dump", env=env).returncode == 2
    assert run("restore.sh", env=env).returncode == 2
    assert not Path(env["FAKE_LOG"]).exists()


def test_deploy_backs_up_before_it_releases() -> None:
    """Order matters: the backup must come before the release that may migrate."""
    text = (DEPLOY / "deploy.sh").read_text()
    body = text.split("main() {", 1)[1]
    assert body.index("backup_before_deploy") < body.index('release "$sha"')
    assert "nothing was deployed" in body


def test_deploy_scripts_are_executable_in_git() -> None:
    """The server runs what git checks out. A script stored as 100644 cannot be run
    directly ("Permission denied"), which once slipped through when an index reset
    dropped a chmod. deploy.sh and cron call backup.sh through bash anyway; this keeps
    the modes right for people running them by hand."""
    out = subprocess.run(["git", "ls-files", "-s", "deploy/"], cwd=ROOT, capture_output=True, text=True)
    if out.returncode != 0 or not out.stdout:
        pytest.skip("not a git checkout")
    modes = {line.split("\t")[1]: line.split()[0] for line in out.stdout.splitlines()}
    scripts = {path: mode for path, mode in modes.items() if path.endswith(".sh")}
    assert scripts and all(mode == "100755" for mode in scripts.values()), scripts


def test_backup_runs_through_bash_not_the_executable_bit() -> None:
    text = (DEPLOY / "deploy.sh").read_text()
    assert "bash deploy/backup.sh pre-deploy" in text
    assert "/bin/bash $PWD/deploy/backup.sh nightly" in text
    assert "[ ! -x deploy/backup.sh ]" not in text


def test_deploy_keeps_exactly_one_current_cron_line(tmp_path: Path) -> None:
    """Runs deploy.sh's schedule_nightly_backup against a fake crontab: it adds the line,
    replaces an outdated one, keeps other people's lines, and never duplicates."""
    text = (DEPLOY / "deploy.sh").read_text()
    func = "schedule_nightly_backup() {" + text.split("schedule_nightly_backup() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "crontab"
    fake.write_text('#!/usr/bin/env bash\nf="$HOME/crontab.txt"\n'
                    'if [ "$1" = "-l" ]; then [ -f "$f" ] && cat "$f" || exit 1; else cat > "$f"; fi\n', newline="\n")
    fake.chmod(fake.stat().st_mode | stat.S_IEXEC)
    script = tmp_path / "run.sh"
    script.write_text(func + 'cd /app-dir 2>/dev/null || true\nPWD=/app; schedule_nightly_backup\n', newline="\n")
    env = {**os.environ, "HOME": _posix(tmp_path),
           "PATH": _posix(bin_dir) + (":/usr/bin:/bin" if sys.platform == "win32" else os.pathsep + os.environ["PATH"])}
    tab = tmp_path / "crontab.txt"

    def lines() -> list[str]:
        subprocess.run([BASH, _posix(script)], env=env, check=True, capture_output=True)
        return tab.read_text().splitlines()

    first = lines()
    assert len(first) == 1 and first[0].startswith("30 2 * * * /bin/bash /app/deploy/backup.sh nightly")
    assert lines() == first                                   # run again: unchanged
    tab.write_text("0 5 * * 1 echo mine\n30 2 * * * /app/deploy/backup.sh nightly >> x 2>&1\n")
    upgraded = lines()
    assert upgraded == ["0 5 * * 1 echo mine", first[0]]      # old line replaced, other kept
