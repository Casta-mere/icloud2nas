"""Tests for the icloud2nas-deploy skill's deploy.sh against a fake docker and a fake ssh.

The skill lives in .agent/skills/icloud2nas-deploy/; fake_docker.py is the fake docker. Every run
goes through run_deploy() with a fake ssh first on PATH, so no test can reach a real host.

    make test ARGS=tests/test_deploy_skill.py
"""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

HERE = Path(__file__).resolve().parent
DEPLOY = HERE.parent / ".agent" / "skills" / "icloud2nas-deploy" / "deploy.sh"
EXAMPLE = DEPLOY.parent / "deploy.env.example"
FAKE_DOCKER = HERE / "fake_docker.py"
REPO = "ghcr.io/casta-mere/icloud2nas"
SERVICE = "icloud2nas"

# Requires -o BatchMode=yes, skips "-o X" pairs, logs the host, runs the remote command here.
FAKE_SSH = r"""#!/bin/sh
batch=no
while [ "$#" -gt 0 ] && [ "$1" = -o ]; do
  if [ "$2" = BatchMode=yes ]; then batch=yes; fi
  shift 2
done
if [ "$batch" != yes ]; then echo "fake ssh: -o BatchMode=yes is missing" >&2; exit 255; fi
case $1 in -*) echo "fake ssh: unexpected option $1" >&2; exit 255 ;; esac
printf '%s\n' "$1" >> "$FAKE_SSH_HOSTS"
shift
FAKE_VIA_SSH=1
export FAKE_VIA_SSH
exec sh -c "$*"
"""


def default_state() -> dict:
    """Running 0.1.0 (sha256:old) from :latest; the registry's :latest is now 0.1.1 (sha256:new)."""
    return {
        "uses_tag": True,
        "repo": REPO,
        "service": SERVICE,
        "registry": {
            f"{REPO}:latest": "sha256:new",
            f"{REPO}:0.1.1": "sha256:new",
            f"{REPO}:0.1.0": "sha256:old",
        },
        "local": {f"{REPO}:latest": "sha256:old"},
        "labels": {"sha256:old": "0.1.0", "sha256:new": "0.1.1"},
        "container": {"id": "cid-old", "ref": f"{REPO}:latest", "image": "sha256:old"},
        "workers": [0],
        "health": ["running|healthy"],
        "calls": [],
    }


@dataclass
class Result:
    rc: int
    out: str
    err: str
    state: dict
    calls: list[dict]
    ssh_hosts: list[str]

    @property
    def output(self) -> str:
        return self.out + self.err

    def calls_of(self, *prefix: str) -> list[dict]:
        return [c for c in self.calls if c["argv"][: len(prefix)] == list(prefix)]

    def indices(self, *prefix: str) -> list[int]:
        return [i for i, c in enumerate(self.calls) if c["argv"][: len(prefix)] == list(prefix)]


def host_dir(tmp_path: Path) -> Path:
    """The compose directory on the 'target'. Its name has a space on purpose."""
    path = tmp_path / "host dir"
    path.mkdir(exist_ok=True)
    return path


def run_deploy(
    tmp_path: Path,
    state: dict,
    *args: str,
    ssh: str | None = "",
    env: dict | None = None,
    config: bool = True,
) -> Result:
    """Run deploy.sh with --config <tmp>/deploy.env; ssh=None leaves I2N_DEPLOY_SSH unset.

    config=False passes no --config (the target then comes from `env`, if anywhere).
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    docker = bin_dir / "docker"
    docker.write_text(
        f'#!/bin/sh\nexec {shlex.quote(sys.executable)} {shlex.quote(str(FAKE_DOCKER))} "$@"\n'
    )
    fake_ssh = bin_dir / "ssh"
    fake_ssh.write_text(FAKE_SSH)
    docker.chmod(0o755)
    fake_ssh.chmod(0o755)

    target = host_dir(tmp_path)
    state_file = tmp_path / "docker-state.json"
    state_file.write_text(json.dumps(state))
    hosts_file = tmp_path / "ssh_hosts"
    hosts_file.unlink(missing_ok=True)

    config_file = tmp_path / "deploy.env"
    lines = [
        f"I2N_DEPLOY_DIR={shlex.quote(str(target))}",
        f"I2N_DEPLOY_SERVICE={SERVICE}",
    ]
    if ssh is not None:
        lines.append(f"I2N_DEPLOY_SSH={shlex.quote(ssh)}")
    config_file.write_text("\n".join(lines) + "\n")

    run_env = {k: v for k, v in os.environ.items() if not k.startswith("I2N_")}
    run_env.update(
        PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        FAKE_DOCKER_STATE=str(state_file),
        FAKE_SSH_HOSTS=str(hosts_file),
        I2N_DEPLOY_TIMEOUT="2",
        I2N_DEPLOY_POLL="0",
    )
    run_env.update(env or {})
    proc = subprocess.run(
        [str(DEPLOY), *(["--config", str(config_file)] if config else []), *args],
        cwd=tmp_path,
        env=run_env,
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        timeout=120,
    )
    new_state = json.loads(state_file.read_text())
    result = Result(
        rc=proc.returncode,
        out=proc.stdout,
        err=proc.stderr,
        state=new_state,
        calls=new_state["calls"],
        ssh_hosts=hosts_file.read_text().splitlines() if hosts_file.exists() else [],
    )
    # Every command ran inside the compose dir, whose name has a space: the cd is quoted.
    assert all(c["cwd"] == str(target) for c in result.calls), result.calls
    return result


# --- Task 4: configuration ------------------------------------------------------------------


def test_missing_config_fails(tmp_path):
    missing = tmp_path / "nope.env"
    r = run_deploy(tmp_path, default_state(), "--config", str(missing))
    assert r.rc == 1, r.output
    assert str(missing) in r.err
    assert r.calls == []


def test_no_target_refuses_and_names_the_variables(tmp_path):
    r = run_deploy(tmp_path, default_state(), config=False)
    assert r.rc == 1, r.output
    assert "no deployment target" in r.err
    for name in ("I2N_DEPLOY_SSH", "I2N_DEPLOY_DIR", "I2N_DEPLOY_SERVICE", "--config"):
        assert name in r.err
    assert "deploy.env.example" in r.err
    assert r.calls == []
    assert r.ssh_hosts == []


def test_target_from_environment(tmp_path):
    env = {
        "I2N_DEPLOY_SSH": "envhost",
        "I2N_DEPLOY_DIR": str(host_dir(tmp_path)),
        "I2N_DEPLOY_SERVICE": SERVICE,
    }
    r = run_deploy(tmp_path, default_state(), config=False, env=env)
    assert r.rc == 0, r.output
    assert "0.1.0 -> 0.1.1" in r.out
    assert r.calls
    assert all(c["via_ssh"] == "1" for c in r.calls)
    assert set(r.ssh_hosts) == {"envhost"}


def test_config_file_ignores_target_in_environment(tmp_path):
    # The config leaves I2N_DEPLOY_SSH unset (= this machine); a stray one in the caller's shell
    # must not send the run to another host.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    env = {
        "I2N_DEPLOY_SSH": "strayhost",
        "I2N_DEPLOY_DIR": str(elsewhere),
        "I2N_DEPLOY_SERVICE": "other",
    }
    r = run_deploy(tmp_path, default_state(), ssh=None, env=env)
    assert r.rc == 0, r.output
    assert r.ssh_hosts == []
    assert all(c["via_ssh"] is None for c in r.calls)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("I2N_DEPLOY_SSH=\nI2N_DEPLOY_DIR=\nI2N_DEPLOY_SERVICE=icloud2nas\n", "DIR is empty"),
        ("I2N_DEPLOY_DIR=relative/dir\nI2N_DEPLOY_SERVICE=icloud2nas\n", "absolute path"),
        ("I2N_DEPLOY_DIR=/srv/icloud2nas\n", "I2N_DEPLOY_SERVICE is empty"),
    ],
    ids=["empty-dir", "relative-dir", "no-service"],
)
def test_incomplete_config_fails(tmp_path, text, message):
    bad = tmp_path / "bad.env"
    bad.write_text(text)
    r = run_deploy(tmp_path, default_state(), "--config", str(bad))
    assert r.rc == 1, r.output
    assert message in r.err
    assert str(bad) in r.err
    assert r.calls == []


def test_example_config_sets_every_variable_and_no_host():
    values = {}
    for line in EXAMPLE.read_text().splitlines():
        if line and not line.startswith("#"):
            name, _, value = line.partition("=")
            values[name] = value
    assert set(values) == {"I2N_DEPLOY_SSH", "I2N_DEPLOY_DIR", "I2N_DEPLOY_SERVICE"}
    assert values["I2N_DEPLOY_SSH"] == ""
    assert values["I2N_DEPLOY_SERVICE"] == SERVICE


def test_skill_has_no_owner_specific_target():
    for path in DEPLOY.parent.iterdir():
        text = path.read_text()
        for needle in ("ssh nas", "/volume2", "/Users/", "test.env"):
            assert needle not in text, (path.name, needle)


def test_unknown_option_is_usage_error(tmp_path):
    r = run_deploy(tmp_path, default_state(), "--nope")
    assert r.rc == 2, r.output
    assert r.calls == []


# --- Task 4: updating -----------------------------------------------------------------------


def test_updates_and_waits_for_healthy(tmp_path):
    state = default_state()
    state["health"] = ["running|starting", "running|healthy"]
    r = run_deploy(tmp_path, state)
    assert r.rc == 0, r.output
    assert "0.1.0 -> 0.1.1" in r.out
    pulls, ups = r.indices("compose", "pull"), r.indices("compose", "up")
    assert pulls and ups and pulls[0] < ups[0]
    assert r.state["container"]["image"] == "sha256:new"
    assert r.state["health"] == ["running|healthy"]  # it waited past "starting"
    assert all(c["via_ssh"] is None for c in r.calls)
    assert r.ssh_hosts == []


def test_already_up_to_date_does_not_restart(tmp_path):
    state = default_state()
    state["local"][f"{REPO}:latest"] = "sha256:new"
    state["container"] = {"id": "cid-new", "ref": f"{REPO}:latest", "image": "sha256:new"}
    r = run_deploy(tmp_path, state)
    assert r.rc == 0, r.output
    assert "already up to date (version 0.1.1)" in r.out
    assert not r.indices("compose", "up")
    assert r.state["container"] == state["container"]


def test_no_healthcheck_succeeds_once_running(tmp_path):
    state = default_state()
    state["health"] = ["running|none"]
    r = run_deploy(tmp_path, state)
    assert r.rc == 0, r.output
    assert "0.1.0 -> 0.1.1" in r.out
    assert "no healthcheck" in r.output


def test_no_running_container_starts_it(tmp_path):
    state = default_state()
    state["container"] = None
    r = run_deploy(tmp_path, state)
    assert r.rc == 0, r.output
    assert "none -> 0.1.1" in r.out
    assert not r.indices("exec")
    assert r.state["container"]["image"] == "sha256:new"


def test_ssh_mode_wraps_every_command(tmp_path):
    r = run_deploy(tmp_path, default_state(), ssh="testhost")
    assert r.rc == 0, r.output
    assert r.calls
    assert all(c["via_ssh"] == "1" for c in r.calls)
    assert set(r.ssh_hosts) == {"testhost"}


# --- Task 4: failures and rollback hints ----------------------------------------------------


def test_unhealthy_fails_with_logs_and_rollback_hint(tmp_path):
    state = default_state()
    state["health"] = ["running|unhealthy"]
    r = run_deploy(tmp_path, state)
    assert r.rc == 1, r.output
    assert "unhealthy" in r.output
    assert "fake log line" in r.output
    hints = [line for line in r.output.splitlines() if "deploy.sh" in line]
    assert hints, r.output
    assert hints[-1].endswith(" 0.1.0")
    assert str(tmp_path / "deploy.env") in hints[-1]


def test_rollback_hint_repeats_a_target_from_the_environment(tmp_path):
    state = default_state()
    state["health"] = ["running|unhealthy"]
    target = str(host_dir(tmp_path))
    env = {"I2N_DEPLOY_SSH": "", "I2N_DEPLOY_DIR": target, "I2N_DEPLOY_SERVICE": SERVICE}
    r = run_deploy(tmp_path, state, config=False, env=env)
    assert r.rc == 1, r.output
    (hint,) = [line for line in r.err.splitlines() if line.startswith("rollback:")]
    assert hint == (
        f"rollback: I2N_DEPLOY_SSH='' I2N_DEPLOY_DIR={shlex.quote(target)}"
        f" I2N_DEPLOY_SERVICE={SERVICE} {DEPLOY} 0.1.0"
    )


@pytest.mark.parametrize("status", ["exited", "dead", "restarting"])
def test_container_exited_fails_fast(tmp_path, status):
    state = default_state()
    state["health"] = [f"{status}|none"]
    started = time.monotonic()
    r = run_deploy(tmp_path, state, env={"I2N_DEPLOY_TIMEOUT": "30"})
    assert time.monotonic() - started < 10
    assert r.rc == 1, r.output
    assert status in r.err
    assert "fake log line" in r.output


def test_timeout_fails(tmp_path):
    state = default_state()
    state["health"] = ["running|starting"]
    r = run_deploy(tmp_path, state)
    assert r.rc == 1, r.output
    assert "timed out" in r.err
    assert "fake log line" in r.output


def test_rollback_hint_without_version_label(tmp_path):
    state = default_state()
    state["local"]["icloud2nas:local"] = "sha256:local"
    state["container"] = {"id": "cid-local", "ref": "icloud2nas:local", "image": "sha256:local"}
    state["health"] = ["running|unhealthy"]
    r = run_deploy(tmp_path, state)
    assert r.rc == 1, r.output
    assert "image: icloud2nas:local" in r.output


def test_failed_pull_changes_nothing(tmp_path):
    state = default_state()
    del state["registry"][f"{REPO}:latest"]
    r = run_deploy(tmp_path, state)
    assert r.rc == 1, r.output
    assert r.indices("compose", "pull")
    assert not r.indices("compose", "up")
    assert r.state["container"] == state["container"]
    assert not (host_dir(tmp_path) / ".env").exists()


# --- Task 4: running-sync check -------------------------------------------------------------


def test_running_sync_refuses(tmp_path):
    state = default_state()
    state["workers"] = [1]
    r = run_deploy(tmp_path, state)
    assert r.rc == 3, r.output
    assert "sync is running" in r.err
    assert "--force" in r.err
    assert not r.indices("compose", "pull")
    assert not r.indices("compose", "up")


@pytest.mark.parametrize("status", ["restarting", "exited", "created", "dead"])
def test_container_not_running_skips_sync_check(tmp_path, status):
    # A crash-looping release (0.2.0 on 2026-11-05) can't be exec'd into; nothing runs in it,
    # so a rollback must not need --force.
    state = default_state()
    state["run_status"] = [status]
    state["workers"] = [1]  # would refuse if the probe ran
    r = run_deploy(tmp_path, state)
    assert r.rc == 0, r.output
    assert f"the container is {status}" in r.output
    assert not r.indices("exec")
    assert r.state["container"]["image"] == "sha256:new"


def test_paused_container_still_runs_sync_check(tmp_path):
    state = default_state()
    state["run_status"] = ["paused"]
    state["workers"] = [1]
    r = run_deploy(tmp_path, state)
    assert r.rc == 3, r.output
    assert r.indices("exec")
    assert not r.indices("compose", "up")


def test_force_skips_sync_check(tmp_path):
    state = default_state()
    state["workers"] = [1]
    r = run_deploy(tmp_path, state, "--force")
    assert r.rc == 0, r.output
    assert not r.indices("exec")
    assert r.state["container"]["image"] == "sha256:new"


def test_sync_started_during_pull_refuses(tmp_path):
    state = default_state()
    state["workers"] = [0, 1]
    r = run_deploy(tmp_path, state)
    assert r.rc == 3, r.output
    assert "sync is running" in r.err
    (pull,) = r.indices("compose", "pull")
    first, second = r.indices("exec")
    assert first < pull < second
    assert not r.indices("compose", "up")
    assert r.state["container"] == state["container"]


@pytest.mark.parametrize("marker", ["icloud2nas.worker", "icloud2nas-worker"])
def test_worker_probe_counts_real_processes_not_itself(tmp_path, marker):
    idle, busy = tmp_path / "idle", tmp_path / "busy"
    idle.mkdir()
    busy.mkdir()

    state = default_state()
    state["workers"] = "real"
    r = run_deploy(idle, state)
    assert r.rc == 0, r.output
    assert r.state["probe_results"] == [0, 0]

    dummy = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)", marker])
    try:
        r = run_deploy(busy, state)
        assert r.rc == 3, r.output
        assert r.state["probe_results"] == [1]
    finally:
        dummy.kill()
        dummy.wait()


# --- Task 5: TAG (pin, unpin, roll back) ----------------------------------------------------


def running(state: dict, tag: str, image: str) -> dict:
    """Make `state` run REPO:<tag> as image `image` (also on the host)."""
    state["local"][f"{REPO}:{tag}"] = image
    state["container"] = {"id": f"cid-{tag}", "ref": f"{REPO}:{tag}", "image": image}
    return state


@pytest.mark.parametrize("ssh", ["", "testhost"], ids=["local", "ssh"])
def test_pin_writes_env_after_pull(tmp_path, ssh):
    env_file = host_dir(tmp_path) / ".env"
    env_file.write_text("FOO=bar\n")
    r = run_deploy(tmp_path, default_state(), "0.1.0", ssh=ssh)
    assert r.rc == 0, r.output
    assert env_file.read_text().splitlines() == ["FOO=bar", "I2N_TAG=0.1.0"]
    (pull,) = r.calls_of("compose", "pull")
    assert pull["i2n_tag_env"] == "0.1.0"
    assert pull["dotenv"] == "FOO=bar\n"  # the pin is written only after the pull
    (up,) = r.calls_of("compose", "up")
    assert "I2N_TAG=0.1.0" in up["dotenv"]
    assert r.state["container"]["ref"] == f"{REPO}:0.1.0"


def test_pin_replaces_existing_pin(tmp_path):
    env_file = host_dir(tmp_path) / ".env"
    env_file.write_text("I2N_TAG=0.1.0\nFOO=bar\n")
    state = running(default_state(), "0.1.0", "sha256:old")
    r = run_deploy(tmp_path, state, "0.1.1")
    assert r.rc == 0, r.output
    lines = env_file.read_text().splitlines()
    assert [line for line in lines if line.startswith("I2N_TAG=")] == ["I2N_TAG=0.1.1"]
    assert "FOO=bar" in lines
    assert "0.1.0 -> 0.1.1" in r.out


def test_latest_removes_pin(tmp_path):
    env_file = host_dir(tmp_path) / ".env"
    env_file.write_text("I2N_TAG=0.1.0\nFOO=bar\n")
    state = running(default_state(), "0.1.0", "sha256:old")
    r = run_deploy(tmp_path, state, "latest")
    assert r.rc == 0, r.output
    assert env_file.read_text().splitlines() == ["FOO=bar"]
    assert r.state["container"]["ref"] == f"{REPO}:latest"
    assert "0.1.0 -> 0.1.1" in r.out


@pytest.mark.parametrize("before", [None, "FOO=bar\nI2N_TAG=0.1.0"], ids=["absent", "pinned"])
def test_failed_pull_of_pin_leaves_env_untouched(tmp_path, before):
    env_file = host_dir(tmp_path) / ".env"
    if before is not None:
        env_file.write_bytes(before.encode())  # no trailing newline: must stay byte-identical
    state = default_state()
    r = run_deploy(tmp_path, state, "9.9.9")
    assert r.rc == 1, r.output
    assert [c["i2n_tag_env"] for c in r.calls_of("compose", "pull")] == ["9.9.9"]
    assert not r.indices("compose", "up")
    assert r.state["container"] == state["container"]
    if before is None:
        assert not env_file.exists()
    else:
        assert env_file.read_bytes() == before.encode()
    left = sorted(p.name for p in host_dir(tmp_path).iterdir())
    assert left == ([] if before is None else [".env"])


def test_pin_refused_when_compose_ignores_i2n_tag(tmp_path):
    env_file = host_dir(tmp_path) / ".env"
    env_file.write_text("FOO=bar\n")
    state = default_state()
    state["uses_tag"] = False
    r = run_deploy(tmp_path, state, "0.1.0")
    assert r.rc == 1, r.output
    assert "does not use I2N_TAG" in r.err
    assert not r.indices("compose", "pull")
    assert not r.indices("compose", "up")
    assert env_file.read_text() == "FOO=bar\n"


@pytest.mark.parametrize(
    "tag",
    ["x;touch pwned", "$(touch pwned)", "`touch pwned`", "a b", "", ".x", "x/y", "é", "x" * 129],
)
def test_bad_tag_is_usage_error(tmp_path, tag):
    r = run_deploy(tmp_path, default_state(), tag)
    assert r.rc == 2, r.output
    assert r.calls == []
    assert not list(tmp_path.rglob("pwned"))


def test_longest_tag_is_accepted(tmp_path):
    tag = "x" * 128
    state = default_state()
    state["registry"][f"{REPO}:{tag}"] = "sha256:new"
    r = run_deploy(tmp_path, state, tag)
    assert r.rc == 0, r.output
    assert (host_dir(tmp_path) / ".env").read_text() == f"I2N_TAG={tag}\n"


def test_same_pin_same_image_is_up_to_date(tmp_path):
    env_file = host_dir(tmp_path) / ".env"
    env_file.write_text("I2N_TAG=0.1.0\n")
    state = running(default_state(), "0.1.0", "sha256:old")
    r = run_deploy(tmp_path, state, "0.1.0")
    assert r.rc == 0, r.output
    assert "already up to date (version 0.1.0)" in r.out
    assert not r.indices("compose", "up")
    assert env_file.read_text() == "I2N_TAG=0.1.0\n"


def test_pin_change_with_same_image_restarts(tmp_path):
    state = running(default_state(), "latest", "sha256:new")
    state["registry"][f"{REPO}:main"] = "sha256:new"
    r = run_deploy(tmp_path, state, "main")
    assert r.rc == 0, r.output
    assert r.indices("compose", "up")
    assert (host_dir(tmp_path) / ".env").read_text().splitlines() == ["I2N_TAG=main"]
    assert r.state["container"]["ref"] == f"{REPO}:main"
    assert "0.1.1 -> 0.1.1" in r.out


def test_failed_pin_without_label_says_how_to_restore_env(tmp_path):
    state = default_state()
    state["local"]["icloud2nas:local"] = "sha256:local"
    state["container"] = {"id": "cid-local", "ref": "icloud2nas:local", "image": "sha256:local"}
    state["health"] = ["running|unhealthy"]
    r = run_deploy(tmp_path, state, "0.1.0")
    assert r.rc == 1, r.output
    assert "image: icloud2nas:local" in r.output
    assert "no I2N_TAG line" in r.output


def test_sync_started_during_pull_leaves_pin_untouched(tmp_path):
    # The sync re-check runs before the pin is written, so a refusal changes nothing.
    env_file = host_dir(tmp_path) / ".env"
    before = b"FOO=bar\nI2N_TAG=0.1.1"  # no trailing newline: must stay byte-identical
    env_file.write_bytes(before)
    state = running(default_state(), "0.1.1", "sha256:new")
    state["workers"] = [0, 1]
    r = run_deploy(tmp_path, state, "0.1.0")  # would change the pin to 0.1.0
    assert r.rc == 3, r.output
    assert "sync is running" in r.err
    assert r.indices("compose", "pull")
    assert not r.indices("compose", "up")
    assert env_file.read_bytes() == before
    assert sorted(p.name for p in host_dir(tmp_path).iterdir()) == [".env"]
    assert r.state["container"] == state["container"]
