---
name: icloud2nas-deploy
description: Update, pin or roll back an icloud2nas deployment that runs the public GHCR image ghcr.io/casta-mere/icloud2nas with docker compose (on this machine or over ssh), then wait until the container is healthy. Use when the user asks to deploy, update or upgrade icloud2nas, move it to a specific version, or roll it back.
---

# icloud2nas-deploy

`deploy.sh`, in the same folder as this `SKILL.md`, updates an icloud2nas docker compose
deployment by **pulling** its image and restarting the service, then waits until the container
is healthy. It never builds images. Run it by its path in this skill folder (resolve the folder
this file was loaded from; don't assume a fixed location), from the machine the user is on.

## The target

deploy.sh has **no built-in target**. It reads three variables:

- `I2N_DEPLOY_SSH`: ssh host of the docker host (a `~/.ssh/config` Host or `user@host`; it must
  log in without a password prompt). Empty means docker on this machine.
- `I2N_DEPLOY_DIR`: absolute path of the directory holding `compose.yaml` on that host.
- `I2N_DEPLOY_SERVICE`: the compose service (`icloud2nas` in `compose.example.yaml`).

Pass them as `--config FILE`, a shell file of `VAR=value` lines (`deploy.env.example` in this
folder is a template). With `--config` the file alone decides the target; without it the three
variables come from the environment, and with neither deploy.sh refuses (exit 1) and lists them.

If the user didn't name a config file (or a target you already know from this conversation or
their own instructions), **ask them which one to use**. If they have none, offer to write one from
`deploy.env.example` with their values, outside the repository (for example
`~/.config/icloud2nas-deploy/<name>.env`). Don't guess hosts or paths.

Pinning only works when the target's compose image line is
`image: ghcr.io/casta-mere/icloud2nas:${I2N_TAG:-latest}` (as in `compose.example.yaml`).
Otherwise the script refuses with `does not use I2N_TAG` before pulling anything.

## Usage

```sh
D=<this skill folder>
C=<the user's config file>
$D/deploy.sh --config $C              # update to what compose resolves (latest unless pinned)
$D/deploy.sh --config $C 0.1.0        # pin I2N_TAG=0.1.0 in .env and switch (roll back)
$D/deploy.sh --config $C latest       # remove the pin, follow :latest again
```

- Pass a `TAG` only when the user asked for a specific version or a rollback. `latest` unpins.
  A TAG must match `^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$`.
- **Never pass `--force`** unless the user says so in this conversation. It skips the
  running-sync check, and restarting the container interrupts a sync that is running.
- Optional environment: `I2N_DEPLOY_TIMEOUT` (seconds to wait for healthy, default 180),
  `I2N_DEPLOY_POLL` (seconds between checks, default 3).

## What it does

1. Loads the target. A missing `--config` file, no target at all, an empty or relative
   `I2N_DEPLOY_DIR` or an empty `I2N_DEPLOY_SERVICE` fails before anything runs.
2. Reads the running container (image ref, image id, `org.opencontainers.image.version`).
3. Refuses (exit 3) if a sync worker runs in the container. A container that is `restarting`
   (crash loop), `exited`, `created` or `dead` runs nothing, so the check is skipped for it and
   a rollback from a crash-looping release needs no `--force`.
4. Resolves the image (with `I2N_TAG=<TAG>` in the command's environment when a TAG is given)
   and pulls it. **A failed pull changes nothing.** If the pulled image is the one already
   running and the pin doesn't change, it prints `already up to date (version V)` and exits 0
   without restarting.
5. Checks for a running sync again (one may have started during the pull). A refusal here
   (exit 3) also changes nothing: `.env` is still as it was.
6. Writes or removes the `I2N_TAG` line in `<DIR>/.env`, keeping the other lines, then runs
   `docker compose up -d <service>`.
7. Waits for `healthy`. It fails right away on `unhealthy`, `exited`, `dead` or `restarting`, and
   after the timeout otherwise. An image without a healthcheck counts as done once the container
   is running.
8. Prints `OLD -> NEW` (`unknown` when the old image had no version label, `none` when nothing
   ran before). On failure it prints the last 50 log lines and a rollback hint.

## Exit codes and what to tell the user

| Code | Meaning | What to do |
|---|---|---|
| 0 | Updated (`OLD -> NEW`) or `already up to date` | Report the line. |
| 1 | Failure: no target, config, pull, `.env`, unhealthy, exited, timed out | No target: ask for a config (see above). Otherwise report the error, the log lines and the rollback hint exactly. Don't run the rollback yourself unless the user asks. |
| 2 | Usage error (unknown option, bad TAG, bad timeout) | Fix the invocation. |
| 3 | Refused: a sync is running | Tell the user a sync is running, and ask whether to wait or to restart anyway with `--force`. |

Report the script's output faithfully, including failures. Don't summarise a failure as success.

## Tests

The tests are `tests/test_deploy_skill.py` (with the fake `docker` in `tests/fake_docker.py`) in
the icloud2nas repository. They run `deploy.sh` against a fake `docker` and a fake `ssh` and never
reach a real host. From an icloud2nas checkout:

```sh
make test ARGS=tests/test_deploy_skill.py
```

After editing `deploy.sh`, also run `shellcheck deploy.sh` (CI does). The script must keep working
under macOS `/bin/bash` 3.2: no associative arrays, `mapfile`, `${x,,}`, `|&`, `&>>`, `sed -i`,
`readlink -f` or `timeout`.
