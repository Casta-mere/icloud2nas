#!/usr/bin/env python3
"""Fake `docker` for the deploy.sh tests.

The tests install it as <tmp>/bin/docker (a sh wrapper that execs this file) and put that first
on PATH. It keeps its state in the JSON file named by $FAKE_DOCKER_STATE:

- uses_tag (bool): the compose image line is `repo:${I2N_TAG:-latest}`; when false, `repo:latest`
- repo (str), service (str): image repository and the only compose service it knows
- registry, local (ref -> image id): what `pull` can fetch, and what is on the host
- labels (image id -> org.opencontainers.image.version)
- container ({id, ref, image} or null): the service's container
- workers (list of ints, one consumed per `exec`, the last one repeats; or "real", which runs the
  probe for real with this Python and records its answer in probe_results)
- health (list of "status|health", one consumed per health inspect, the last one repeats)
- run_status (list of State.Status strings for the sync check's plain status inspect, one
  consumed per call, the last one repeats; default ["running"])
- calls: every invocation appends {argv, cwd, i2n_tag_env, via_ssh, dotenv}

Only the exact commands deploy.sh uses are implemented; anything else exits 99.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from pathlib import Path

STATE = Path(os.environ["FAKE_DOCKER_STATE"])
UNSUPPORTED = 99


def fail(msg: str, rc: int = 1) -> int:
    print(f"fake docker: {msg}", file=sys.stderr)
    return rc


def dotenv() -> str | None:
    path = Path.cwd() / ".env"
    return path.read_text() if path.exists() else None


def resolve(state: dict) -> str:
    """The image ref compose would use: env I2N_TAG, else the .env pin, else latest."""
    tag = None
    if state["uses_tag"]:
        tag = os.environ.get("I2N_TAG")
        if tag is None:
            for line in (dotenv() or "").splitlines():
                if line.startswith("I2N_TAG="):
                    tag = line[len("I2N_TAG=") :]
    return f"{state['repo']}:{tag or 'latest'}"


def next_of(seq: list):
    """Consume one item; the last one repeats."""
    return seq.pop(0) if len(seq) > 1 else seq[0]


def compose(state: dict, args: list[str]) -> int:
    if not args or args[-1] != state["service"]:
        return fail(f"unknown service in {args}", UNSUPPORTED)
    sub = args[:-1]
    container = state["container"]
    if sub == ["ps", "-q"]:
        if container:
            print(container["id"])
        return 0
    if sub == ["config", "--images"]:
        print(resolve(state))
        return 0
    if sub == ["pull"]:
        ref = resolve(state)
        if ref not in state["registry"]:
            return fail(f"manifest for {ref} not found")
        state["local"][ref] = state["registry"][ref]
        return 0
    if sub == ["up", "-d"]:
        ref = resolve(state)
        image = state["local"].get(ref)
        if image is None:
            return fail(f"image {ref} is not on this host")
        if container is None or container["image"] != image or container["ref"] != ref:
            state["container"] = {"id": "cid-" + uuid.uuid4().hex[:12], "ref": ref, "image": image}
        return 0
    if sub == ["logs", "--tail", "50"]:
        print("fake log line")
        return 0
    return fail(f"unsupported: compose {args}", UNSUPPORTED)


def inspect(state: dict, args: list[str]) -> int:
    if len(args) != 3 or args[0] != "-f":
        return fail(f"unsupported: inspect {args}", UNSUPPORTED)
    fmt, cid = args[1], args[2]
    container = state["container"]
    if container is None or container["id"] != cid:
        return fail(f"no such object: {cid}")
    if "Config.Image" in fmt:
        label = state["labels"].get(container["image"], "")
        print(f"{container['ref']}|{container['image']}|{label}")
        return 0
    if fmt == "{{.State.Status}}":
        print(next_of(state.setdefault("run_status", ["running"])))
        return 0
    if "State.Status" in fmt:
        print(next_of(state["health"]))
        return 0
    return fail(f"unsupported inspect format {fmt!r}", UNSUPPORTED)


def image_inspect(state: dict, args: list[str]) -> int:
    if len(args) != 3 or args[:2] != ["-f", "{{.Id}}"]:
        return fail(f"unsupported: image inspect {args}", UNSUPPORTED)
    image = state["local"].get(args[2])
    if image is None:
        return fail(f"no such image: {args[2]}")
    print(image)
    return 0


def docker_exec(state: dict, args: list[str]) -> int:
    if len(args) != 4 or args[1:3] != ["python", "-c"]:
        return fail(f"unsupported: exec {args}", UNSUPPORTED)
    container = state["container"]
    if container is None or container["id"] != args[0]:
        return fail(f"no such container: {args[0]}")
    probe = args[3]
    if state["workers"] == "real":
        # Run the probe here, against this container's /proc. The extra argument puts
        # "icloud2nas.worker" on the probe's own command line, so a probe that counted
        # itself would answer 1 instead of 0.
        done = subprocess.run(
            [sys.executable, "-c", probe, "icloud2nas.worker"], capture_output=True, text=True
        )
        sys.stderr.write(done.stderr)
        if done.returncode == 0:
            state.setdefault("probe_results", []).append(int(done.stdout))
        sys.stdout.write(done.stdout)
        return done.returncode
    print(next_of(state["workers"]) if state["workers"] else 0)
    return 0


def main(argv: list[str]) -> int:
    state = json.loads(STATE.read_text())
    state["calls"].append(
        {
            "argv": argv,
            "cwd": os.getcwd(),
            "i2n_tag_env": os.environ.get("I2N_TAG"),
            "via_ssh": os.environ.get("FAKE_VIA_SSH"),
            "dotenv": dotenv(),
        }
    )
    try:
        if argv[:1] == ["compose"]:
            return compose(state, argv[1:])
        if argv[:1] == ["inspect"]:
            return inspect(state, argv[1:])
        if argv[:2] == ["image", "inspect"]:
            return image_inspect(state, argv[2:])
        if argv[:1] == ["exec"]:
            return docker_exec(state, argv[1:])
        return fail(f"unsupported: {argv}", UNSUPPORTED)
    finally:
        tmp = STATE.with_name(STATE.name + ".tmp")
        tmp.write_text(json.dumps(state, indent=1))
        os.replace(tmp, STATE)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
