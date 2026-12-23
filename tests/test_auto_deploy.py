"""scripts/auto-deploy.sh (spec §16.2) against real git repos and fake docker / curl."""
# ruff: noqa: S603, S607  (fixed commands on temp repos)

import os
import shutil
import subprocess
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "scripts" / "auto-deploy.sh"

pytestmark = pytest.mark.skipif(shutil.which("flock") is None, reason="needs Linux flock")

FAKE_DOCKER = """#!/bin/bash
echo "docker $*" >> "$CALLS"
case "$*" in
  "compose config"*) echo '{"services":{"proxy":{"environment":{"OBOT_HTTP_PORT":"80"}}}}' ;;
  "compose ps -aq api") echo cid ;;
  "inspect"*cid) echo running-image ;;
  "compose build"*) exit "${BUILD_RC:-0}" ;;
esac
"""
FAKE_CURL = """#!/bin/bash
case "$*" in
  *api.github.com*) echo "{\\"workflow_runs\\":[{\\"conclusion\\":$CI}]}" ;;
  *) exit "${HEALTH_RC:-0}" ;;
esac
"""


def git(cwd: Path, *args: str) -> str:
    cmd = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args]
    return subprocess.run(cmd, cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def server(tmp_path: Path):
    """A deployed clone one commit behind origin/main; returns (clone, run)."""
    origin = tmp_path / "origin"
    (origin / "scripts").mkdir(parents=True)
    shutil.copy(SCRIPT, origin / "scripts")
    git(origin, "init", "-q", "-b", "main")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "one")
    clone = tmp_path / "obot" / "Obot-Server"
    clone.parent.mkdir()
    git(tmp_path, "clone", "-q", str(origin), str(clone))
    (origin / "deploy").mkdir()
    (origin / "deploy" / "nginx.conf.template").write_text("new")
    git(origin, "add", ".")
    git(origin, "commit", "-qm", "two")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in {"docker": FAKE_DOCKER, "curl": FAKE_CURL, "sleep": "#!/bin/bash\n"}.items():
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    calls = tmp_path / "calls"

    def run(*args: str, ci: str = '"success"', **env: str) -> tuple[int, str]:
        calls.write_text("")
        done = subprocess.run(
            ["bash", str(clone / "scripts" / "auto-deploy.sh"), *args],
            env={
                **os.environ,
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "CALLS": str(calls),
                "CI": ci,
                "MIN_FREE_MB": "0",
                **env,
            },
            capture_output=True,
            text=True,
        )
        return done.returncode, calls.read_text()

    return clone, run


def behind(clone: Path) -> bool:
    return git(clone, "rev-parse", "HEAD") != git(clone, "rev-parse", "origin/main")


def test_deploys_a_green_commit_once(server):
    clone, run = server
    code, calls = run()
    assert code == 0
    assert not behind(clone)
    assert "compose build api" in calls
    assert "--force-recreate proxy" in calls  # the commit changed the nginx template
    assert run() == (0, "")


@pytest.mark.parametrize("ci", ["null", '"failure"'])
def test_waits_until_ci_passes(server, ci):
    clone, run = server
    assert run(ci=ci) == (0, "")
    assert behind(clone)


def test_waits_when_memory_is_low(server):
    clone, run = server
    assert run(MIN_FREE_MB="999999999") == (0, "")
    assert behind(clone)


def test_failed_build_leaves_the_running_version(server):
    clone, run = server
    code, calls = run(BUILD_RC="1")
    assert code == 1
    assert "compose up" not in calls
    assert behind(clone)
    assert run() == (0, "")  # not retried
    assert "--force-recreate proxy" in run("--force")[1]  # the template change is not lost


def test_unhealthy_deploy_goes_back_without_migrating_and_is_not_retried(server):
    clone, run = server
    code, calls = run(HEALTH_RC="22")
    assert code == 1
    assert "docker tag running-image obot-server:rollback-auto" in calls
    rollback = calls[calls.index("docker tag obot-server:rollback-auto obot-server:latest") :]
    assert "compose up -d --no-deps api web" in rollback
    assert "compose up -d --no-deps --force-recreate proxy" in rollback
    assert not (clone / "deploy" / "nginx.conf.template").exists()  # the bad config is gone
    assert run() == (0, "")
    assert "compose build api" in run("--force")[1]


def test_refuses_local_commits_on_the_server(server):
    clone, run = server
    git(clone, "commit", "-q", "--allow-empty", "-m", "local")
    assert run() == (1, "")


def test_does_nothing_while_another_deploy_holds_the_lock(server):
    clone, run = server
    lock = clone.parent / ".auto-deploy-web.lock"
    with subprocess.Popen(
        ["flock", str(lock), "-c", "echo held; read _"],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    ) as holder:
        assert holder.stdout.readline() == "held\n"
        assert run() == (0, "")
        holder.stdin.close()
