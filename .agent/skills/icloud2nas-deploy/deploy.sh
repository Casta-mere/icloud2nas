#!/bin/bash
# icloud2nas-deploy: update an icloud2nas docker compose deployment by pulling its image, then wait
# until the container is healthy. Never builds anything.
#
# Usage: deploy.sh [--config FILE] [--force] [TAG]
#
#   --config FILE  Shell file that sets the target (see deploy.env.example next to this script):
#                    I2N_DEPLOY_SSH      ssh host of the docker host; empty = this machine
#                    I2N_DEPLOY_DIR      absolute path of the directory holding compose.yaml
#                    I2N_DEPLOY_SERVICE  compose service name
#                  With --config, the file alone sets the target: I2N_DEPLOY_SSH, _DIR and
#                  _SERVICE in the environment are ignored. Without --config they are read from
#                  the environment. There is no built-in target: with neither, nothing runs.
#   --force        Skip the running-sync check (a restart interrupts a running sync). Not
#                  needed for a container that is restarting (crash loop), exited, created or
#                  dead: nothing runs in it, so the check is skipped for it anyway.
#   TAG            Pin the image tag: I2N_TAG=TAG in DIR/.env (written only after a successful
#                  pull; other lines kept). "latest" removes the pin. Without TAG, update to
#                  whatever the compose file and .env resolve to. The compose image line must
#                  end in :${I2N_TAG:-latest}.
#
# Environment: I2N_DEPLOY_TIMEOUT (seconds to wait for healthy, default 180),
#              I2N_DEPLOY_POLL (seconds between health checks, default 3).
# Exit codes:  0 updated or already up to date, 1 failure, 2 usage error,
#              3 refused because a sync is running.
#
# Runs under macOS /bin/bash 3.2 and on GNU and BSD userlands: no associative arrays, mapfile,
# ${x,,}, |&, &>>, sed -i, readlink -f or timeout. Avoids "$@" and arrays under set -u.

set -u

USAGE='deploy.sh [--config FILE] [--force] [TAG]'
ENV_TMP=.env.icloud2nas-deploy.tmp

# Characters allowed in a TAG (after the first, also "." and "-"). Spelled out: bracket ranges
# such as [A-Z] depend on the locale in bash 3.2.
WORD_CHARS='ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_'

FMT_STATE='{{.Config.Image}}|{{.Image}}|{{index .Config.Labels "org.opencontainers.image.version"}}'
FMT_HEALTH='{{.State.Status}}|{{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}'
FMT_RUN='{{.State.Status}}'

# Prints how many processes in the container run a sync worker (python -m icloud2nas.worker or the
# icloud2nas-worker script). The two names are split in this source so that the probe's own
# command line, and the shell and docker processes that carry it, never match; the probe also
# skips its own pid. Processes that vanish while it reads /proc are ignored.
PROBE='import os
me = os.getpid()
names = ("icloud2nas" + ".worker", "icloud2nas" + "-worker")
n = 0
for pid in os.listdir("/proc"):
    if not pid.isdigit() or int(pid) == me:
        continue
    try:
        with open("/proc/" + pid + "/cmdline", "rb") as f:
            cmdline = f.read().decode("utf-8", "replace")
    except OSError:
        continue
    if any(name in cmdline for name in names):
        n += 1
print(n)'

say() { printf '%s\n' "$*"; }
warn() { printf '%s\n' "$*" >&2; }
die() { warn "error: $*"; exit 1; }
usage_error() {
  warn "usage error: $*"
  warn "usage: $USAGE"
  exit 2
}

# only_chars STR SET: true when every character of STR occurs in SET.
only_chars() {
  local s=$1 i=0
  while [ "$i" -lt "${#s}" ]; do
    case $2 in
      *"${s:$i:1}"*) ;;
      *) return 1 ;;
    esac
    i=$((i + 1))
  done
  return 0
}

is_uint() { [ -n "$1" ] && only_chars "$1" 0123456789; }

# valid_tag TAG: TAG matches ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$
valid_tag() {
  [ "${#1}" -ge 1 ] && [ "${#1}" -le 128 ] &&
    only_chars "${1:0:1}" "$WORD_CHARS" && only_chars "$1" "$WORD_CHARS.-"
}

# shq STR: STR single-quoted for a POSIX shell.
shq() {
  local s=$1 out='' head
  while :; do
    case $s in
      *\'*)
        head=${s%%\'*}
        s=${s#*\'}
        out=$out$head"'\\''"
        ;;
      *) break ;;
    esac
  done
  printf "'%s%s'" "$out" "$s"
}

# disp STR: STR as you would type it in a shell (quoted only when needed).
disp() {
  if [ -n "$1" ] && only_chars "$1" "$WORD_CHARS./:@%+=,-"; then
    printf '%s' "$1"
  else
    shq "$1"
  fi
}

# abspath PATH: absolute form of PATH, whose directory must exist.
abspath() {
  local dir base
  case $1 in
    */*) dir=${1%/*} base=${1##*/} ;;
    *) dir=. base=$1 ;;
  esac
  [ -n "$dir" ] || dir=/
  dir=$(CDPATH='' cd "$dir" && pwd) || return 1
  case $dir in
    */) printf '%s%s' "$dir" "$base" ;;
    *) printf '%s/%s' "$dir" "$base" ;;
  esac
}

first_line() {
  local line=''
  IFS= read -r line <<EOF
$1
EOF
  printf '%s' "$line"
}

# on_target CMD: run the POSIX command CMD inside I2N_DEPLOY_DIR on the target, over ssh or here.
on_target() {
  local cmd
  cmd="cd $(shq "$I2N_DEPLOY_DIR") && $1"
  if [ -z "$I2N_DEPLOY_SSH" ]; then
    sh -c "$cmd" </dev/null
  else
    ssh -o BatchMode=yes "$I2N_DEPLOY_SSH" "$cmd" </dev/null
  fi
}

# read_state CID: sets S_REF, S_ID and S_VER (version label, may be empty) for container CID.
read_state() {
  local out
  out=$(on_target "docker inspect -f $(shq "$FMT_STATE") $(shq "$1")") || return 1
  IFS='|' read -r S_REF S_ID S_VER <<EOF
$(first_line "$out")
EOF
  if [ "$S_VER" = '<no value>' ]; then S_VER=''; fi
  return 0
}

or_unknown() {
  if [ -n "$1" ]; then printf '%s' "$1"; else printf 'unknown'; fi
}

# sync_check: exit 3 if a sync worker runs in the current container. A container that is
# restarting (crash loop), exited, created or dead runs no process, so it can't be running a sync,
# and docker exec would fail on it: the check is skipped. A paused one may be frozen mid-sync, so
# it still goes through docker exec (which fails, asking for --force).
sync_check() {
  local out n run
  if [ -z "$CID" ] || [ "$FORCE" = 1 ]; then return 0; fi
  out=$(on_target "docker inspect -f $(shq "$FMT_RUN") $(shq "$CID")") ||
    die "could not inspect container $CID (pass --force to skip the running-sync check)"
  run=$(first_line "$out")
  case $run in
    restarting | exited | created | dead)
      say "==> the container is $run: no sync can be running in it; skipping the sync check"
      return 0
      ;;
  esac
  say "==> checking for a running sync"
  out=$(on_target "docker exec $(shq "$CID") python -c $(shq "$PROBE")") ||
    die "could not check for a running sync in container $CID (pass --force to skip this check)"
  n=$(first_line "$out")
  is_uint "$n" || die "unexpected answer from the sync check: $(disp "$out")"
  if [ "$n" -gt 0 ]; then
    warn "refused: a sync is running ($n worker process(es) in $I2N_DEPLOY_SERVICE);" \
      "restarting the container now would interrupt it."
    warn "Run this again once the sync has finished, or pass --force to restart anyway."
    exit 3
  fi
}

# describe_pin LINES: human form of the I2N_TAG lines read from .env ("=value" per line).
describe_pin() {
  if [ -z "$1" ]; then
    printf 'no I2N_TAG line'
  else
    printf 'I2N_TAG%s' "$(first_line "$1")"
  fi
}

rollback_hint() {
  local cmd
  if [ -n "$CID" ] && [ -n "$OLD_VER" ] && valid_tag "$OLD_VER"; then
    # deploy.sh <old version> also re-pins .env, so it undoes a pin change too.
    if [ "$HAVE_CONFIG" = 1 ]; then
      cmd="$(disp "$SELF") --config $(disp "$CONFIG_ABS")"
    else
      cmd="I2N_DEPLOY_SSH=$(disp "$I2N_DEPLOY_SSH") I2N_DEPLOY_DIR=$(disp "$I2N_DEPLOY_DIR")"
      cmd="$cmd I2N_DEPLOY_SERVICE=$(disp "$I2N_DEPLOY_SERVICE") $(disp "$SELF")"
    fi
    warn "rollback: $cmd $OLD_VER"
    return 0
  fi
  if [ -z "$CID" ]; then
    warn "rollback: no $I2N_DEPLOY_SERVICE container was running before this run; nothing to roll back to."
  else
    warn "rollback: the previous image had no usable version label. On $TARGET_DESC, put" \
      "\`image: $OLD_REF\` back in the compose file and run \`docker compose up -d $I2N_DEPLOY_SERVICE\`."
  fi
  if [ "$PIN_WRITTEN" = 1 ]; then
    warn "          This run changed $DOTENV ($PIN_DESC); before it had $(describe_pin "$OLD_PIN")."
  fi
}

# fail MESSAGE: after up -d, report MESSAGE with the last logs and a rollback hint; exit 1.
fail() {
  warn "error: $*"
  warn "--- last 50 log lines of $I2N_DEPLOY_SERVICE ---"
  on_target "docker compose logs --tail 50 $SVC_Q" >&2 || warn "(could not read the logs)"
  warn "---"
  rollback_hint
  exit 1
}

# --- arguments ------------------------------------------------------------------------------

CONFIG='' CONFIG_ABS='' HAVE_CONFIG=0 FORCE=0 TAG='' HAVE_TAG=0
while [ $# -gt 0 ]; do
  case $1 in
    --config)
      [ $# -ge 2 ] || usage_error "--config needs a FILE"
      CONFIG=$2 HAVE_CONFIG=1
      shift 2
      ;;
    --config=*)
      CONFIG=${1#--config=} HAVE_CONFIG=1
      shift
      ;;
    --force)
      FORCE=1
      shift
      ;;
    -h | --help)
      say "usage: $USAGE"
      exit 0
      ;;
    -*) usage_error "unknown option: $(disp "$1")" ;;
    *)
      [ "$HAVE_TAG" = 0 ] || usage_error "only one TAG is allowed"
      TAG=$1 HAVE_TAG=1
      shift
      ;;
  esac
done
if [ "$HAVE_TAG" = 1 ] && ! valid_tag "$TAG"; then
  usage_error "bad TAG $(disp "$TAG"): it must match ^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}\$"
fi

# --- configuration --------------------------------------------------------------------------

# There is no built-in target. With --config the file alone sets it (a variable left over in the
# caller's shell cannot redirect the run); otherwise the environment must.
if [ "$HAVE_CONFIG" = 1 ]; then
  [ -f "$CONFIG" ] || die "config file not found: $CONFIG"
  unset I2N_DEPLOY_SSH I2N_DEPLOY_DIR I2N_DEPLOY_SERVICE
  # shellcheck source=/dev/null
  . "$CONFIG" || die "could not load config file: $CONFIG"
  CONFIG_ABS=$(abspath "$CONFIG") || die "could not resolve config file path: $CONFIG"
  FROM="config file: $CONFIG"
elif [ -z "${I2N_DEPLOY_SSH+x}${I2N_DEPLOY_DIR+x}${I2N_DEPLOY_SERVICE+x}" ]; then
  warn "error: no deployment target. Pass --config FILE, or set in the environment:"
  warn "  I2N_DEPLOY_SSH      ssh host of the docker host (empty = this machine)"
  warn "  I2N_DEPLOY_DIR      absolute path of the directory holding compose.yaml"
  warn "  I2N_DEPLOY_SERVICE  compose service name (icloud2nas in compose.example.yaml)"
  warn "A config file sets the same variables; see deploy.env.example next to this script."
  exit 1
else
  FROM='environment'
fi
I2N_DEPLOY_SSH=${I2N_DEPLOY_SSH-}
I2N_DEPLOY_DIR=${I2N_DEPLOY_DIR-}
I2N_DEPLOY_SERVICE=${I2N_DEPLOY_SERVICE-}
[ -n "$I2N_DEPLOY_DIR" ] || die "I2N_DEPLOY_DIR is empty ($FROM)"
case $I2N_DEPLOY_DIR in
  /*) ;;
  *) die "I2N_DEPLOY_DIR must be an absolute path: $I2N_DEPLOY_DIR ($FROM)" ;;
esac
[ -n "$I2N_DEPLOY_SERVICE" ] || die "I2N_DEPLOY_SERVICE is empty ($FROM)"
case $I2N_DEPLOY_SSH in
  -*) die "I2N_DEPLOY_SSH must be a host, not an ssh option: $I2N_DEPLOY_SSH" ;;
esac

TIMEOUT=${I2N_DEPLOY_TIMEOUT:-180}
POLL=${I2N_DEPLOY_POLL:-3}
is_uint "$TIMEOUT" || usage_error "I2N_DEPLOY_TIMEOUT must be whole seconds: $(disp "$TIMEOUT")"
is_uint "$POLL" || usage_error "I2N_DEPLOY_POLL must be whole seconds: $(disp "$POLL")"

SELF=$(abspath "$0") || SELF=$0
SVC_Q=$(shq "$I2N_DEPLOY_SERVICE")
DOTENV="$I2N_DEPLOY_DIR/.env"
PIN_WRITTEN=0 PIN_CHANGE=0 OLD_PIN='' PIN_DESC=''
# Resolving and pulling see the requested tag through the environment, before .env changes.
ENVP=''
if [ "$HAVE_TAG" = 1 ]; then ENVP="I2N_TAG=$(shq "$TAG") "; fi
if [ -n "$I2N_DEPLOY_SSH" ]; then
  TARGET_DESC="$I2N_DEPLOY_SSH:$I2N_DEPLOY_DIR"
else
  TARGET_DESC="this machine:$I2N_DEPLOY_DIR"
fi

# For a local target, an I2N_TAG exported in this shell would override the compose .env pin.
unset I2N_TAG

# --- current state --------------------------------------------------------------------------

say "==> target: $TARGET_DESC (service $I2N_DEPLOY_SERVICE)"
out=$(on_target "docker compose ps -q $SVC_Q") ||
  die "could not list the $I2N_DEPLOY_SERVICE container on $TARGET_DESC (wrong directory or service, or docker unreachable?)"
CID=$(first_line "$out")
OLD_REF='' OLD_ID='' OLD_VER=''
if [ -n "$CID" ]; then
  read_state "$CID" || die "could not inspect container $CID"
  OLD_REF=$S_REF OLD_ID=$S_ID OLD_VER=$S_VER
  say "==> running: $OLD_REF (version $(or_unknown "$OLD_VER"), image $OLD_ID)"
else
  say "==> running: no $I2N_DEPLOY_SERVICE container"
fi
if [ "$FORCE" = 1 ]; then say "==> --force: skipping the running-sync check"; fi

sync_check

# --- resolve and pull -----------------------------------------------------------------------

out=$(on_target "${ENVP}docker compose config --images $SVC_Q") ||
  die "could not resolve the image of $I2N_DEPLOY_SERVICE (docker compose config failed)"
REF=$(first_line "$out")
[ -n "$REF" ] || die "docker compose config printed no image for $I2N_DEPLOY_SERVICE"
if [ "$HAVE_TAG" = 1 ]; then
  case $REF in
    *":$TAG") ;;
    *)
      die "the compose file does not use I2N_TAG: with I2N_TAG=$TAG the image is still $REF." \
        "Make its image line end in :\${I2N_TAG:-latest}. Nothing was changed."
      ;;
  esac
  out=$(on_target "if [ -f .env ]; then sed -n 's/^I2N_TAG=/=/p' .env; fi") ||
    die "could not read $DOTENV; nothing was changed"
  OLD_PIN=$out
  if [ "$TAG" = latest ]; then
    if [ -n "$OLD_PIN" ]; then PIN_CHANGE=1; fi
  elif [ "$OLD_PIN" != "=$TAG" ]; then
    PIN_CHANGE=1
  fi
fi
say "==> target image: $REF"

say "==> pulling $REF"
on_target "${ENVP}docker compose pull $SVC_Q" >&2 ||
  die "pull of $REF failed; nothing was changed (the container and .env are as they were)"
out=$(on_target "docker image inspect -f '{{.Id}}' $(shq "$REF")") ||
  die "could not inspect the pulled image $REF; nothing was changed"
NEW_ID=$(first_line "$out")

if [ -n "$CID" ] && [ "$NEW_ID" = "$OLD_ID" ] && [ "$PIN_CHANGE" = 0 ]; then
  say "already up to date (version $(or_unknown "$OLD_VER"))"
  exit 0
fi

# A sync may have started while the pull ran. Checked before the pin is written, so a refusal
# leaves .env as it was.
sync_check

# --- pin ------------------------------------------------------------------------------------

# .env is rewritten through a temp file (cp -p keeps its mode) and mv; awk ends every kept line
# with a newline, so the appended pin never joins a last line that had none.
if [ "$PIN_CHANGE" = 1 ]; then
  KEEP="cp -p .env $ENV_TMP && awk '!/^I2N_TAG=/' .env > $ENV_TMP"
  if [ "$TAG" = latest ]; then
    PIN_DESC='I2N_TAG pin removed'
    say "==> removing the I2N_TAG pin from $DOTENV"
    PIN_CMD="$KEEP && mv $ENV_TMP .env"
  else
    PIN_DESC="pinned I2N_TAG=$TAG"
    say "==> pinning I2N_TAG=$TAG in $DOTENV"
    PIN_CMD="if [ -f .env ]; then $KEEP; else : > $ENV_TMP; fi"
    PIN_CMD="$PIN_CMD && printf '%s\\n' $(shq "I2N_TAG=$TAG") >> $ENV_TMP && mv $ENV_TMP .env"
  fi
  on_target "$PIN_CMD" || die "could not update $DOTENV; the container was not restarted"
  PIN_WRITTEN=1
fi

# --- restart --------------------------------------------------------------------------------

say "==> docker compose up -d $I2N_DEPLOY_SERVICE"
on_target "docker compose up -d $SVC_Q" >&2 || fail "docker compose up -d failed"

out=$(on_target "docker compose ps -q $SVC_Q") || fail "could not find the container after up -d"
NEW_CID=$(first_line "$out")
[ -n "$NEW_CID" ] || fail "the $I2N_DEPLOY_SERVICE container is not running after up -d (it exited)"
read_state "$NEW_CID" || fail "could not inspect the new container $NEW_CID"
NEW_VER=$S_VER
[ "$S_ID" = "$NEW_ID" ] ||
  fail "the container runs image $S_ID, not the pulled $NEW_ID ($REF)"

# --- wait for healthy -----------------------------------------------------------------------

say "==> waiting up to ${TIMEOUT}s for $I2N_DEPLOY_SERVICE to become healthy"
NOTE=''
STARTED=$SECONDS
while :; do
  out=$(on_target "docker inspect -f $(shq "$FMT_HEALTH") $(shq "$NEW_CID")") ||
    fail "could not inspect the new container $NEW_CID"
  IFS='|' read -r STATUS HEALTH <<EOF
$(first_line "$out")
EOF
  case $STATUS in
    exited | dead | restarting) fail "the container $STATUS (health: $HEALTH)" ;;
  esac
  case $HEALTH in
    healthy) break ;;
    unhealthy) fail "the container is unhealthy" ;;
    none)
      if [ "$STATUS" = running ]; then
        NOTE=' (no healthcheck in the image; the container is running)'
        break
      fi
      ;;
  esac
  if [ $((SECONDS - STARTED)) -ge "$TIMEOUT" ]; then
    fail "timed out after ${TIMEOUT}s waiting for healthy (last: $STATUS, health $HEALTH)"
  fi
  sleep "$POLL"
done

if [ -n "$CID" ]; then OLD_SHOWN=$(or_unknown "$OLD_VER"); else OLD_SHOWN=none; fi
say "updated $I2N_DEPLOY_SERVICE: $OLD_SHOWN -> $(or_unknown "$NEW_VER") ($REF)$NOTE"
exit 0
