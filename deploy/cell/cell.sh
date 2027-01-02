#!/usr/bin/env bash
# A cell: Adam's daemon and an agent loop, each in a container of its own, on
# a Docker network of their own. docs/cells.md says what the loop's container
# shares with what, and why.
#
# Runs under macOS's bash 3.2 and Linux's bash 5.

set -euo pipefail

# For a shell inside a container: says so and fails when the folder $1, which
# is mounted there under its own path, lies under a folder the container's
# user cannot enter. A cell under /root is the case: inside a container /root
# is root's alone, whoever owns the cell's folders on the host.
reachable='
reachable() {
  parent="$1"; closed=""
  while [ "$parent" != / ]; do
    parent="$(dirname "$parent")"
    [ -x "$parent" ] || closed="$parent"
  done
  [ -n "$closed" ] || return 0
  echo "cell.sh: the cell lies under $closed, which the container'"'"'s user (uid $(id -u)) cannot enter: inside a container that folder is root'"'"'s alone. Put the cell elsewhere, such as /srv/agents/NAME." >&2
  exit 1
}'

here="$(cd "$(dirname "$0")" && pwd -P)"
root="$(cd "$here/../.." && pwd -P)"
# The folder inside the daemon's container that outlives it: ~/.adam of its user.
state_inside=/home/adam/.adam
# The system-call filter the browser's own sandbox needs (seccomp/README.md).
seccomp_default="$here/seccomp/chrome.json"

hash() { if command -v sha256sum >/dev/null; then sha256sum; else shasum -a 256; fi | cut -c "1-$1"; }

# Adam's version, such as 0.1.0-3f9a2c1b4d5e: the one in pyproject.toml, and a
# hash of the files both images are made from. So a changed checkout never
# takes the name of an image an agent still runs on, with or without git.
adam_version() {
  (
    cd "$root"
    printf '%s-' "$(sed -n 's/^version = "\(.*\)"$/\1/p' pyproject.toml | head -n 1)"
    find pyproject.toml uv.lock README.md LICENSE .python-version src \
      deploy/cell/adam-display deploy/cell/adam-loop deploy/cell/adam-session deploy/cell/tmux.conf \
      deploy/cell/preflight.py deploy/cell/daemon.Dockerfile* deploy/cell/loop.Dockerfile* \
      -type f ! -path '*/__pycache__/*' | LC_ALL=C sort | while IFS= read -r file; do
        echo "$file $(hash 64 < "$file") $([ ! -x "$file" ] || echo x)"
      done | hash 12
  )
}

# The daemon's image: Adam on Debian's Chromium, or on the image
# ADAM_BASE_IMAGE names, and then named after that image: its name without
# registry and folders, its tag, and a hash of all of it, as two registries may
# have the same (registry.example/team/browser:1.2 gives browser-1.2-<hash>).
base="${ADAM_BASE_IMAGE:-}"
platform="${ADAM_DAEMON_PLATFORM:-}"
base_tag=chromium
if [ -n "$base" ]; then
  base_tag="${base%%@*}"
  base_tag="${base_tag##*/}"
  base_tag="${base_tag/:/-}"
  base_tag="${base_tag:0:80}-$(printf %s "$base" | hash 8)"
fi
daemon_image="${ADAM_IMAGE:-}"
loop_image="${ADAM_LOOP_IMAGE:-}"
# Where nothing else names an image, it has the name of this checkout's.
name_daemon() { [ -n "$daemon_image" ] || daemon_image="adam-daemon:$base_tag-$(adam_version)"; }
name_loop() { [ -n "$loop_image" ] || loop_image="adam-loop:$(adam_version)"; }
name_images() { name_daemon; name_loop; }
# Marks the network as this script's, so that `down` removes no other.
label=adam.cell

usage() {
  cat <<EOF
Usage: cell.sh build
       cell.sh built
       cell.sh images
       cell.sh adam   --cell DIR ARGUMENTS...
       cell.sh check  --cell DIR [--seccomp FILE]
       cell.sh up     --cell DIR [options] [-- LOOP ARGUMENTS...]
       cell.sh attach [--name NAME]
       cell.sh links  [--name NAME] [--follow]
       cell.sh status [--name NAME]
       cell.sh ready  [--name NAME]
       cell.sh down   [--name NAME] [--keep]
       cell.sh restore [--name NAME] [--stopped]
       cell.sh forget [--name NAME]

A cell is one folder DIR with three parts: DIR/home, the agent home;
DIR/state, the daemon's browser profiles, vault and proxies; DIR/loop, the
home of the loop's user, with the loop's settings and sign-in. Its two
containers, NAME-daemon and NAME-loop, share the Docker network NAME. The
loop's container sees the agent home, read-only but for wiki/ and workspace/,
and DIR/loop; never DIR/state. The tools are published nowhere; the handoff
desk is published where [handoff] in DIR/home/adam.toml says.

Two files in DIR, both optional, say how this cell's daemon runs. Neither is
in the loop's reach.
  DIR/daemon-image    one line: the daemon's image for this cell, in place of
                      the default, so that a cell made for one browser is
                      never started on another by mistake
  DIR/daemon-options  words added to the \`docker run\` of the daemon's
                      container, one a line (a line that is empty or starts
                      with # is skipped): a mount, a variable or a bound that
                      this cell's browser needs. They come last: of an
                      option with one value, such as --memory, given
                      twice, Docker takes the last

build   Build the two images: the daemon's, with the browser, and the loop's.
        Fetches from the network. After Adam has changed, build again.
built   Succeed if both images named by the build settings are available.
images  Print the names of both, the daemon's first. Unless the environment
        names them, they end in this checkout's version of Adam.
adam    Run the adam command for the cell's home and state:
        \`init --contained\` first, then \`account set github\`,
        \`proxy add\` and the like. It runs in the daemon's image the cell
        names, else the one its daemon was started on, else this checkout's.
check   Check the images and settings, then start the browser on a temporary
        profile and read a local page with the daemon's display and sandbox.
up      Start the cell: the network, then the daemon, then the loop in the tmux
        session \`agent\`. Both containers start again after a reboot.
attach  Attach to the loop's tmux session, where the loop runs and where you
        sign it in. Leave without stopping the agent: Ctrl+B, then D.
links   The daemon's output, where the links for a person appear.
status  What of the cell exists and runs.
ready   Wait until the daemon answers the loop's container and the loop runs
        and stays up, for at most ADAM_READY_SECONDS (240). Fails, with what
        both printed last, when a container or the loop ends instead.
down    Stop and remove both containers and the network. DIR stays as it is.
        With --keep, set the two containers aside instead, stopped, so that
        \`up\` can start others in their place. Both must be there.
restore Remove the containers that took the place of those set aside, and start
        those just as they were, on the images they had. Also after a
        \`down --keep\` or a \`restore\` that was cut off. With --stopped,
        bring them back without starting them.
forget  Remove the containers that were set aside.

Options:
  --cell DIR             the cell's folder
  --name NAME            the network, and the containers NAME-daemon and
                         NAME-loop; lowercase letters, digits and hyphens
                         (default: adam)
  --loop LOOP            claude or codex (default: claude)
  --seccomp FILE         the system-call filter of the daemon's container
                         (default: seccomp/chrome.json beside this script)
  --cpuset LIST          pin both containers to these processors, such as 8-15,
                         so that cells on one server keep to their own
                         (default: neither is pinned)
  --runtime RUNTIME      the Docker runtime of the loop's container, such as
                         runsc for gVisor (default: runsc when Docker has it)
  --dns LIST             the resolvers the loop's container asks under gVisor,
                         such as 1.1.1.1,9.9.9.9 (default: the ones this
                         machine asks)
  --keep                 down: set the containers aside for \`restore\`
  --stopped              restore: do not start the containers yet
  --follow               links: keep printing the daemon's output
  --dry-run              up: check everything, then print the commands instead
                         of running them
  --settings FILE        up --dry-run: check FILE in place of
                         DIR/home/adam.toml, before a cell that may be running
                         is taken down for it

Environment:
  ADAM_BASE_IMAGE        build the daemon's image on this image instead of
                         Debian with its Chromium: for another browser (see
                         docs/browser.md, "A browser of your own")
  ADAM_BROWSER_EXECUTABLE
                         check and up: absolute path to the executable in a
                         Linux browser bundle. The daemon gets its entire
                         folder read-only. Leave [browser] executable unset.
  ADAM_DAEMON_PLATFORM   build the daemon's image for this platform, such as
                         linux/amd64, when the base image is not made for
                         this machine's own (it is then run for the platform
                         it was built for)
  ADAM_IMAGE             the daemon's image (default: adam-daemon:chromium-
                         <version>, with ADAM_BASE_IMAGE's name for chromium);
                         a cell's DIR/daemon-image comes before it
  ADAM_LOOP_IMAGE        the loop's image (default: adam-loop:<version>)
EOF
}

die() { echo "cell.sh: $*" >&2; exit 1; }
warn() { echo "cell.sh: warning: $*" >&2; }
note() { echo "cell.sh: $*" >&2; }

# An absolute path without symbolic links, for a folder that exists.
real_path() { (cd "$1" && pwd -P); }
# The same for a file.
real_file() { echo "$(cd "$(dirname "$1")" && pwd -P)/$(basename "$1")"; }

print_command() {
  local word
  for word in "$@"; do printf '%q ' "$word"; done
  echo
}

# Makes the cell's folders that are missing, before Docker would: Docker makes
# a folder it is told to mount as root's, and both containers' users are uid
# 1000. Run as root, as on a server, the new folders are given to that user. A
# folder that is there already stays whose it is.
make_folders() {
  local folder
  for folder in "$@"; do
    [ -d "$folder" ] && continue
    mkdir -p "$folder"
    [ "$(id -u)" != 0 ] || chown 1000:1000 "$folder"
  done
}

# The cell's own options for the daemon's container, from the file $1 if it
# is there: one word of `docker run` a line, as it stands (no quoting, so a
# path may hold spaces). Empty lines and lines that start with # are skipped.
extra=()
read_options() {
  local line
  extra=()
  [ -f "$1" ] || return 0
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    case "$line" in ''|'#'*) continue ;; esac
    extra+=("$line")
  done < "$1"
}

# The resolvers this machine asks, as far as a container reaches them, as a
# list such as 1.1.1.1,9.9.9.9. The machine's own loopback (systemd-resolved's
# 127.0.0.53) is out of a container's reach; the resolvers it stands for are
# in the second file.
host_resolvers() {
  local file found
  for file in /etc/resolv.conf /run/systemd/resolve/resolv.conf; do
    [ -r "$file" ] || continue
    found="$(awk '$1 == "nameserver" && $2 ~ /^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$/ && $2 !~ /^127\./ {print $2}' "$file" \
      | head -n 3 | tr '\n' ,)"
    [ -z "$found" ] || { echo "${found%,}"; return; }
  done
}

# The address the daemon is given on the cell's network: the one after the
# gateway's, which is the first of the network's.
daemon_address() {
  local subnet a b c d
  subnet="$(docker network inspect --format '{{range .IPAM.Config}}{{.Subnet}} {{end}}' "$1")"
  subnet="${subnet%% *}"
  IFS=. read -r a b c d <<EOF
${subnet%/*}
EOF
  [[ "$d" =~ ^[0-9]+$ ]] || die "the network $1 has no IPv4 addresses to give the daemon one of (its first subnet is \"$subnet\")."
  echo "$a.$b.$c.$((d + 2))"
}

# Whether there is a container $1. Anything but a clear no ends the script:
# what follows may remove or start containers.
exists() {
  local said
  said="$(docker container inspect "$1" 2>&1 >/dev/null)" && return
  case "$said" in *"No such container"*) return 1 ;; esac
  die "Docker did not say whether there is a container $1: $said"
}
running() { [ "$(docker container inspect --format '{{.State.Running}}' "$1" 2>/dev/null)" = true ]; }
# By its whole name: Docker also takes the start of a network's ID for a name,
# and a name such as cafe or 8a16 would find a network that is not meant.
has_network() { [ "$(docker network inspect --format '{{.Name}}' "$1" 2>/dev/null)" = "$1" ]; }
# Whether a container is on the cell's own network: what makes it this cell's.
# A network that is gone counts as the cell's: Docker removes a network whose
# containers are stopped (`docker network rm`, `docker network prune`), and
# its containers, still naming it, would otherwise stay in the way of `up`
# with no way for `down` to remove them.
in_cell() {
  { ours "$2" || ! has_network "$2"; } \
    && [ "$(docker container inspect --format "{{with index .NetworkSettings.Networks \"$2\"}}yes{{end}}" "$1" 2>/dev/null)" = yes ]
}
ours() { [ "$(docker network inspect --format "{{index .Labels \"$label\"}}" "$1" 2>/dev/null)" = "$1" ]; }

# One label of a host name, not only digits, not localhost: the name the
# daemon goes by on the cell's network (preflight.py checks the same).
is_host_name() {
  local form='^[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?$' digits='^[0-9]+$'
  [[ "$1" =~ $form ]] && ! [[ "$1" =~ $digits ]] \
    && [ "$(echo "$1" | tr '[:upper:]' '[:lower:]')" != localhost ]
}

cell=""
name=adam
loop=claude
seccomp=""
cpuset=""
runtime=""
dns=""
follow=0
keep=0
stopped=0
dry_run=0
settings=""

# Reads the options the command allows (a list such as "--name --dry-run");
# what follows them stays in `rest`.
rest=()
parse() {
  local allowed=" $1 "; shift
  while [ $# -gt 0 ]; do
    case "$1" in
      --) shift; break ;;
      -*)
        case "$allowed" in
          *" $1 "*) ;;
          *) die "unknown option $1 here (see '$0 --help')" ;;
        esac
        case "$1" in
          --follow) follow=1; shift; continue ;;
          --keep) keep=1; shift; continue ;;
          --stopped) stopped=1; shift; continue ;;
          --dry-run) dry_run=1; shift; continue ;;
        esac
        [ $# -ge 2 ] || die "$1 needs a value (see '$0 --help')"
        case "$1" in
          --cell) cell="$2" ;;
          --name) name="$2" ;;
          --loop) loop="$2" ;;
          --seccomp) seccomp="$2" ;;
          --cpuset) cpuset="$2" ;;
          --runtime) runtime="$2" ;;
          --dns) dns="$2" ;;
          --settings) settings="$2" ;;
        esac
        shift 2
        ;;
      *) break ;;
    esac
  done
  rest=(${@+"$@"})
  local form='^[a-z0-9]([a-z0-9-]{0,40}[a-z0-9])?$'
  [[ "$name" =~ $form ]] || die "--name $name: use lowercase letters, digits and hyphens, at most 42 of them"
}

no_arguments() {
  [ ${#rest[@]} -eq 0 ] || die "unexpected arguments: ${rest[*]} (see '$0 --help')"
}

# The daemon's image for the cell in $1: the one its file daemon-image names,
# when it has one, else the one named above.
cell_image() {
  local file="$1/daemon-image" named=""
  [ ! -d "$file" ] || die "$file is a folder; the cell's image is named in a file there."
  [ -f "$file" ] || return 0
  IFS= read -r named < "$file" || true
  named="${named%$'\r'}"
  [ -n "$named" ] || die "$file names no image in its first line. Write the daemon's image there, or remove the file."
  daemon_image="$named"
}

# The daemon's image is run for the platform it was built for, so that an
# image for another one (ADAM_DAEMON_PLATFORM at build) needs nothing said again.
on_platform=()
run_platform() {
  local built
  built="$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$daemon_image" 2>/dev/null)" || built=""
  on_platform=()
  case "$built" in ?*/?*) on_platform=(--platform "$built") ;; esac
}

cmd_build() {
  [ $# -eq 0 ] || die "build takes no arguments"
  # Both every time: an image that is here already may hold an older Adam, and
  # what has not changed is taken from Docker's cache.
  local on_base=() for_platform=()
  name_images
  [ -z "$base" ] || on_base=(--build-arg "BASE_IMAGE=$base")
  [ -z "$platform" ] || for_platform=(--platform "$platform")
  # Without the record of when it was built, which gives an image a new ID each
  # time although nothing in it changed (Docker 28.0 with containerd's store).
  export BUILDX_NO_DEFAULT_ATTESTATIONS=1
  docker build ${for_platform[@]+"${for_platform[@]}"} ${on_base[@]+"${on_base[@]}"} \
    --tag "$daemon_image" --file "$here/daemon.Dockerfile" "$root"
  echo "Built $daemon_image."
  docker build --tag "$loop_image" --file "$here/loop.Dockerfile" "$root"
  echo "Built $loop_image."
}

cmd_built() {
  [ $# -eq 0 ] || die "built takes no arguments"
  name_images
  docker image inspect "$daemon_image" "$loop_image" >/dev/null 2>&1
}

cmd_images() {
  [ $# -eq 0 ] || die "images takes no arguments"
  name_images
  printf '%s\n' "$daemon_image" "$loop_image"
}

select_daemon() {
  cell_image "$cell"
  name_daemon
  docker image inspect "$daemon_image" >/dev/null 2>&1 || die "no image $daemon_image here: run '$0 build' first."
  run_platform
}

cmd_adam() {
  { [ "${1:-}" = --cell ] && [ $# -ge 2 ]; } || die "say which cell first: $0 adam --cell DIR ARGUMENTS..."
  cell="$2"; shift 2
  mkdir -p "$cell"
  cell="$(real_path "$cell")"
  # Beside a daemon the same Adam: another version might write the vault in a
  # way the daemon that runs cannot read.
  local mounted daemon id said
  if [ ! -e "$cell/daemon-image" ]; then
    mounted="$(docker ps --all --filter "volume=$cell/home" --format '{{.Names}}')"
    daemon="$(echo "$mounted" | grep -e '-daemon$' | head -n 1 || true)"
    if [ -n "$daemon" ]; then
      # By ID: the image's name may have gone to another since.
      id="$(docker container inspect --format '{{.Image}}' "$daemon")"
      said="$(docker image inspect "$id" 2>&1 >/dev/null)" || case "$said" in
        *[Nn]"o such image"*) die "the image $daemon runs on was built anew under the same name and can no longer be started. Restart or update the cell, then try again." ;;
        *) die "Docker did not say whether the image $daemon runs on is here: $said" ;;
      esac
      daemon_image="$id"
    fi
  fi
  select_daemon
  make_folders "$cell/home" "$cell/state"
  local terminal=(--interactive)
  if [ -t 0 ] && [ -t 1 ]; then terminal=(--interactive --tty); fi
  # Without the image's entrypoint: the adam command needs no display. A
  # folder the container's user cannot write is named before adam trips on it.
  exec docker run --rm ${on_platform[@]+"${on_platform[@]}"} "${terminal[@]}" --user 1000:1000 \
    --volume "$cell/home:$cell/home" --volume "$cell/state:$state_inside" --workdir "$cell/home" \
    --entrypoint sh "$daemon_image" -c "$reachable"'
      reachable "$PWD"
      for folder in "$PWD" "$0"; do
        [ -w "$folder" ] && continue
        echo "cell.sh: the folder mounted at $folder cannot be written by the container'"'"'s user (uid $(id -u)). On the host, give it to that user: chown -R $(id -u) <that folder>." >&2
        exit 1
      done
      exec adam "$@"' "$state_inside" ${@+"$@"}
}

# A Linux distribution of Chrome needs the libraries and resources beside
# its executable. Mount the whole bundle in the daemon, never in the loop.
browser_bundle() {
  local exe="${ADAM_BROWSER_EXECUTABLE:-}" folder inside=/opt/adam-browser-bundle
  [ -n "$exe" ] || return 0
  [[ "$exe" = /* && "$exe" != *:* && "$exe" != *[[:cntrl:]]* ]] \
    || die "ADAM_BROWSER_EXECUTABLE must be an absolute path without colons or control characters."
  [ -f "$exe" ] && [ -x "$exe" ] && [ ! -L "$exe" ] \
    || die "ADAM_BROWSER_EXECUTABLE must name an executable file in the bundle itself."
  folder="$(cd -P "$(dirname "$exe")" && printf '%s/' "$PWD")"
  folder="${folder%/}"
  [[ ! "$folder" -ef / && "$folder" != *:* && "$folder" != *[[:cntrl:]]* ]] \
    || die "ADAM_BROWSER_EXECUTABLE needs a dedicated bundle folder."
  case "$cell/" in "$folder/"*) die "the browser bundle must not contain the cell." ;; esac
  case "$folder/" in
    "$cell/home/"*|"$cell/loop/"*|"$cell/state/"*) die "keep the browser bundle outside home, loop and state." ;;
  esac
  extra+=(--volume "$folder:$inside:ro" --env "ADAM_CHROME=$inside/${exe##*/}")
}

# Keep the offline check and the long-running daemon on the same display,
# browser, user and system-call filter.
daemon_options=()
prepare_daemon() {
  [ -n "$cell" ] || die "say which cell: --cell DIR"
  [ -f "$cell/home/adam.toml" ] || die "no agent home in $cell. Create it first: $0 adam --cell $cell init --contained"
  cell="$(real_path "$cell")"
  select_daemon
  name_loop
  docker image inspect "$loop_image" >/dev/null 2>&1 || die "no image $loop_image here: run '$0 build' first."
  [ -n "$seccomp" ] || seccomp="$seccomp_default"
  [ -f "$seccomp" ] || die "no system-call filter at $seccomp (--seccomp)"
  seccomp="$(real_file "$seccomp")"
  [ ! -d "$cell/daemon-options" ] || die "$cell/daemon-options is a folder; the cell's options for the daemon's container are a file there."
  read_options "$cell/daemon-options"
  local words="${#extra[@]} words"
  [ ${#extra[@]} -ne 1 ] || words="one word"
  [ ${#extra[@]} -eq 0 ] || note "the daemon's container also gets what $cell/daemon-options says ($words)."
  browser_bundle
  daemon_options=(${on_platform[@]+"${on_platform[@]}"}
    --ulimit nofile=65536:65536 --shm-size 2g
    --security-opt "seccomp=$seccomp" --user 1000:1000)
}

# Check settings against the browser and display the daemon will get.
# In addition to the mounts passed by the caller, pass the cell's variables
# and mounts, but no options that are for a container that stays.
preflight() {
  local home="$1"; shift
  local seen=() word takes=0
  for word in ${extra[@]+"${extra[@]}"}; do
    if [ "$takes" = 1 ]; then seen+=("$word"); takes=0; continue; fi
    case "$word" in
      --env|-e|--env-file|--volume|-v|--mount) seen+=("$word"); takes=1 ;;
      --env=*|--env-file=*|--volume=*|--mount=*) seen+=("$word") ;;
    esac
  done
  docker run --rm ${on_platform[@]+"${on_platform[@]}"} --user 1000:1000 "$@" \
    ${seen[@]+"${seen[@]}"} \
    --entrypoint python -- "$daemon_image" /opt/adam-daemon/preflight.py "$home" "$state_inside" \
    || die "$home/adam.toml does not fit the daemon's container; see above."
}

# The cell's own options for the browser check: all but those that only suit a
# container that stays and has a network. Docker (28.0) refuses --restart
# beside --rm and an address or alias without a network, a second --network
# would give the check one, and a name is the running daemon's already.
passing=()
passing_options() {
  local word skip=0
  passing=()
  for word in ${extra[@]+"${extra[@]}"}; do
    if [ "$skip" = 1 ]; then skip=0; continue; fi
    case "${word%%=*}" in
      --restart|--name|--cidfile|--publish|-p|--link|--mac-address|--network|--net|--network-alias|--net-alias|--ip|--ip6|--link-local-ip)
        [[ "$word" = *=* ]] || skip=1 ;;
      -p?*|--publish-all|-P|--detach|-d|--tty|-t) ;;
      *) passing+=("$word") ;;
    esac
  done
}

cmd_check() {
  parse "--cell --seccomp" ${@+"$@"}
  no_arguments
  prepare_daemon
  # Only the settings file is needed. Check settings with empty writable
  # folders in place of the real workspace, wiki, profiles and vault.
  local home="$cell/home" permissions=uid=1000,gid=1000,mode=0700
  local offline=(--network none --volume "$home/adam.toml:$home/adam.toml:ro")
  preflight "$home" "${offline[@]}" --tmpfs "$state_inside:$permissions" \
    --tmpfs "$home/wiki:$permissions" --tmpfs "$home/workspace:$permissions" >/dev/null
  passing_options
  exec docker run --rm "${daemon_options[@]}" "${offline[@]}" \
    ${passing[@]+"${passing[@]}"} -- "$daemon_image" adam check --home "$home" \
    'data:text/html,<title>ok</title><h1>the browser works</h1>'
}

# What the loop's container is to be run with, checked in its own image:
# the folders its user writes, and the daemon's host name from adam.toml.
loop_check="$reachable"'
  reachable "$ADAM_HOME"
  for folder in /home/adam "$ADAM_HOME/wiki" "$ADAM_HOME/workspace"; do
    [ -w "$folder" ] && continue
    echo "cell.sh: the folder mounted at $folder cannot be written by the loop container'"'"'s user (uid $(id -u)). On the host, give it to that user: chown -R $(id -u) <that folder>." >&2
    exit 1
  done
  exec /opt/adam/venv/bin/python -c "$0" "$ADAM_HOME"'
daemon_host='
import sys
from pathlib import Path

from adam.config import ConfigError, load_daemon_config

try:
    print(load_daemon_config(Path(sys.argv[1])).host)
except ConfigError as error:
    sys.exit(f"cell.sh: {error}")
'

cmd_up() {
  parse "--cell --name --loop --seccomp --cpuset --runtime --dns --dry-run --settings" ${@+"$@"}
  case "$loop" in
    claude|codex) ;;
    *) die "--loop is claude or codex, not $loop" ;;
  esac
  # Other settings are only for the checks: the containers read the home's own.
  local instead=()
  if [ -n "$settings" ]; then
    [ "$dry_run" = 1 ] || die "--settings goes with --dry-run: the cell itself runs with DIR/home/adam.toml."
    [ -f "$settings" ] || die "no settings at $settings (--settings)"
    settings="$(real_file "$settings")"
  fi
  prepare_daemon
  local home="$cell/home" state="$cell/state" own="$cell/loop" folder
  for folder in wiki workspace; do
    [ -d "$home/$folder" ] || die "$home has no $folder/ folder; \`$0 adam --cell $cell init --contained\` makes it."
  done
  [ ! -f "$cell/daemon-image" ] || note "the daemon's container runs $daemon_image, the image $cell/daemon-image names."
  [ -z "$settings" ] || instead=(--volume "$settings:$home/adam.toml:ro")
  for folder in "$name-daemon" "$name-loop"; do
    [ -z "$settings" ] || break
    if running "$folder"; then
      die "the container $folder runs already. Stop the cell first: $0 down --name $name"
    elif exists "$folder"; then
      die "a stopped container $folder is in the way. Remove the cell's containers first: $0 down --name $name"
    fi
  done
  if has_network "$name" && ! ours "$name"; then
    die "there is a Docker network $name that cell.sh did not make, and the cell's network must be its own. Choose another --name."
  fi

  make_folders "$state" "$own"

  # gVisor's runsc gives the loop a kernel of its own, when Docker has it.
  if [ -z "$runtime" ]; then
    if docker info --format '{{range $runtime, $_ := .Runtimes}}{{$runtime}}{{"\n"}}{{end}}' | grep -qx runsc; then
      runtime=runsc
    else
      runtime="$(docker info --format '{{.DefaultRuntime}}')"
    fi
  fi
  note "the loop's container runs with the runtime $runtime."
  # gVisor under any of its names, such as runsc-kvm.
  local gvisor=0
  case "$runtime" in runsc*) gvisor=1 ;; esac
  [ "$gvisor" = 1 ] || note "with $runtime the loop shares this machine's kernel: fine for one operator's own agent, not for strangers' agents on one server."

  # gVisor gives the loop's container a network stack of its own, and the
  # resolver Docker runs for a network's names (127.0.0.11) is not part of it:
  # no name resolves there, the daemon's as little as a website's. So under
  # gVisor the daemon gets an address that stays, the loop's container is told
  # the daemon's name for it, and it asks the resolvers named here itself.
  # The loop's container gets the address after the daemon's: left to Docker,
  # it takes the daemon's when it starts first after a reboot, and the daemon
  # then does not start at all.
  local resolvers="" resolver form='^[0-9]+\.[0-9]+\.[0-9]+\.[0-9]+$'
  if [ "$gvisor" = 1 ]; then
    resolvers="${dns:-$(host_resolvers)}"
    [ -n "$resolvers" ] || die "under gVisor the loop's container asks resolvers of its own, and this machine names none a container reaches. Name them: --dns 1.1.1.1,9.9.9.9"
    for resolver in ${resolvers//,/ }; do
      [[ "$resolver" =~ $form ]] || die "--dns $resolvers: $resolver is not an IPv4 address"
    done
  elif [ -n "$dns" ]; then
    warn "--dns is for gVisor only; with $runtime the loop's container asks Docker's resolver, which asks this machine's."
  fi

  local cpus=() list='^[0-9]+(-[0-9]+)?(,[0-9]+(-[0-9]+)?)*$'
  if [ -n "$cpuset" ]; then
    [[ "$cpuset" =~ $list ]] || die "--cpuset $cpuset is not a list of processors such as 0-7 or 8-11,16-19"
    cpus=(--cpuset-cpus "$cpuset")
  fi
  local mounts=(--volume "$home:$home:ro"
    --volume "$home/wiki:$home/wiki" --volume "$home/workspace:$home/workspace"
    --volume "$own:/home/adam")

  local host
  host="$(docker run --rm --runtime "$runtime" --user 1000:1000 "${mounts[@]}" \
    ${instead[@]+"${instead[@]}"} --env "ADAM_HOME=$home" \
    --entrypoint bash "$loop_image" -c "$loop_check" "$daemon_host")" \
    || die "the loop's container cannot start like this; see above."
  is_host_name "$host" || die "$home/adam.toml says [daemon] host = \"$host\". In a cell the loop reaches the tools by the daemon's name on the cell's network, so it must be a host name, such as \"daemon\". A home made with \`$0 adam --cell $cell init --contained\` has it; in another, set under [daemon]:
    host = \"daemon\"
    allow_remote = true"

  # The daemon's side, checked by Adam itself in the daemon's image: what in
  # adam.toml cannot work in that container, and where the desk is published.
  local daemon_mounts=(--volume "$home:$home" --volume "$state:$state_inside")
  local facts tools desk
  facts="$(preflight "$home" "${daemon_mounts[@]}" ${instead[@]+"${instead[@]}"})"
  read -r tools desk <<EOF
$facts
EOF
  { [ "$tools" = "$host" ] && [ -n "$desk" ]; } || die "the check in the image $daemon_image answered \"$facts\", not the daemon's name ($host) and the desk's address: build the images again ($0 build)."

  # The daemon's address is known once the network is there.
  local address="" own_address="" names=() fixed=()
  if [ "$gvisor" = 1 ]; then
    if [ "$dry_run" = 0 ]; then
      if ! has_network "$name"; then
        docker network create --driver bridge --label "$label=$name" "$name" >/dev/null
        echo "Created the network $name."
      fi
      address="$(daemon_address "$name")"
      printf 'nameserver %s\n' ${resolvers//,/ } > "$cell/resolv.conf"
    elif has_network "$name"; then
      address="$(daemon_address "$name")"
    else
      address=DAEMON-ADDRESS; own_address=LOOP-ADDRESS
      note "DAEMON-ADDRESS and LOOP-ADDRESS below stand for the second and third address of the network, known once the network is made."
    fi
    [ -n "$own_address" ] || own_address="${address%.*}.$((${address##*.} + 1))"
    fixed=(--ip "$address")
    names=(--ip "$own_address" --add-host "$host:$address" --volume "$cell/resolv.conf:/etc/resolv.conf:ro")
  fi

  local daemon_run=(docker run --detach --restart unless-stopped
    --label "adam.folder=$cell"
    "${daemon_options[@]}"
    # A host name that stays: the browser ties a profile's lock to it, and
    # takes a lock left by a container that was killed for another machine's.
    --name "$name-daemon" --hostname "$name-daemon"
    # Time for the daemon to quit its browsers, so that their profiles are written out.
    --stop-timeout 60
    ${cpus[@]+"${cpus[@]}"}
    "${daemon_mounts[@]}"
    # Reached by name, by the containers on the cell's network only: the tools
    # are published nowhere. The desk is for a person, on the host.
    --network "$name" --network-alias "$host" --publish "$desk:${desk##*:}"
    ${fixed[@]+"${fixed[@]}"}
    # The cell's own options last, then the end of the options: an option
    # there that lacks its value cannot take the image for it.
    ${extra[@]+"${extra[@]}"} --
    # The container's own 127.0.0.1 is out of reach from the loop's, so the
    # daemon listens on every address in there.
    "$daemon_image" adam serve --home "$home" --listen 0.0.0.0)

  local run=(docker run --detach --restart unless-stopped
    --label "adam.folder=$cell"
    --name "$name-loop" --hostname "$name-loop"
    # Time for a streamed loop's supervisor to end its loop in order.
    --stop-timeout 20
    --network "$name" --runtime "$runtime"
    # Whatever user the image names: the folders are this one's.
    --user 1000:1000
    ${names[@]+"${names[@]}"}
    ${cpus[@]+"${cpus[@]}"}
    # Nothing to gain inside: no capabilities, no setuid, a bound on processes.
    --cap-drop ALL --security-opt no-new-privileges --pids-limit 4096
    --env "ADAM_HOME=$home" --env "ADAM_LOOP=$loop"
    "${mounts[@]}" --workdir "$home/workspace"
    "$loop_image" ${rest[@]+"${rest[@]}"})

  if [ "$dry_run" = 1 ]; then
    has_network "$name" || print_command docker network create --driver bridge --label "$label=$name" "$name"
    [ -z "$resolvers" ] || echo "printf 'nameserver %s\\n' ${resolvers//,/ } > $(printf '%q' "$cell/resolv.conf")"
    print_command "${daemon_run[@]}"
    print_command "${run[@]}"
    return
  fi

  if ! has_network "$name"; then
    docker network create --driver bridge --label "$label=$name" "$name" >/dev/null
    echo "Created the network $name."
  fi
  local undo="$0 down --name $name removes what was made of the cell so far"
  ! exists "$name-daemon-previous" || undo="The containers set aside are still there; docs/cells.md says how to go back to them, settings first"
  "${daemon_run[@]}" >/dev/null || die "the daemon's container did not start; see above. $undo."
  echo "Started $name-daemon."
  "${run[@]}" >/dev/null || die "the loop's container did not start; the daemon's runs. $undo."
  echo "Started $name-loop."
  echo
  echo "Attach to the loop:   $0 attach --name $name   (leave with Ctrl+B, then D)"
  echo "Links for a person:   $0 links --name $name --follow"
}

cmd_attach() {
  parse "--name" ${@+"$@"}
  no_arguments
  running "$name-loop" || die "the container $name-loop does not run; $0 status --name $name says what does."
  exec docker exec --interactive --tty "$name-loop" tmux attach -t agent
}

cmd_links() {
  parse "--name --follow" ${@+"$@"}
  no_arguments
  exists "$name-daemon" || die "there is no container $name-daemon; $0 status --name $name says what there is."
  local options=()
  [ "$follow" = 0 ] || options=(--follow)
  exec docker logs ${options[@]+"${options[@]}"} "$name-daemon"
}

cmd_status() {
  parse "--name" ${@+"$@"}
  no_arguments
  docker ps --all --filter "name=^$name-daemon\$" --filter "name=^$name-loop\$" \
    --format 'table {{.Names}}\t{{.Status}}\t{{.Ports}}'
  if has_network "$name"; then echo "network $name: present"; else echo "network $name: absent"; fi
  if exists "$name-daemon"; then
    echo "daemon image: $(docker container inspect --format '{{.Config.Image}}' "$name-daemon")"
  fi
  if running "$name-loop"; then
    echo "loop runtime: $(docker container inspect --format '{{.HostConfig.Runtime}}' "$name-loop")"
    # What runs under adam-loop in the session's window: the loop's program, or
    # nothing when the loop has ended and a shell waits there.
    docker exec "$name-loop" sh -c '
      pane="$(tmux list-panes -t agent -F "#{pane_pid}" 2>/dev/null)" || { echo "session agent: none"; exit 0; }
      program="$(ps -o comm= --ppid "$pane" | head -n 1)"
      echo "session agent: ${program:-a shell; the loop has ended (attach and run adam-loop)}"'
  fi
}

# What the loop's container says of the loop, in a word: `starting` while the
# daemon does not answer or adam-loop still waits for it, `ended` when a shell
# is all that is left in the loop's window, else `runs`. Python runs isolated:
# the working directory is the agent's, and may hold an adam.py.
loop_state='
read -r host port < <(/opt/adam/venv/bin/python -I -c "
import sys
from pathlib import Path
from adam.config import load_daemon_config
daemon = load_daemon_config(Path(sys.argv[1]))
print(daemon.host, daemon.port)" "$ADAM_HOME")
(exec 3<>"/dev/tcp/$host/$port") 2>/dev/null || { echo starting; exit; }
pane="$(tmux list-panes -t agent -F "#{pane_pid}" 2>/dev/null)" || { echo starting; exit; }
case "$(ps -o comm= --ppid "$pane" | head -n 1)" in
  "") echo ended ;;
  sleep) echo starting ;;
  *) echo runs ;;
esac'

cmd_ready() {
  parse "--name" ${@+"$@"}
  no_arguments
  local which state="" before="" steady=0 why="" seconds="${ADAM_READY_SECONDS:-240}"
  [[ "$seconds" =~ ^[0-9]+$ ]] || die "ADAM_READY_SECONDS is a number of seconds, not $seconds"
  local deadline=$((SECONDS + seconds))
  while [ -z "$why" ]; do
    for which in "$name-daemon" "$name-loop"; do
      # A container that ends is started again by Docker, over and over.
      [ "$(docker container inspect --format '{{.State.Running}} {{.RestartCount}}' "$which" 2>/dev/null)" = "true 0" ] \
        || { why="the container $which does not stay up"; break; }
    done
    [ -z "$why" ] || break
    before="$state"
    state="$(docker exec "$name-loop" timeout 15 bash -c "$loop_state" 2>/dev/null)" || state=starting
    if [ "$state" = "$before" ]; then steady=$((steady + 1)); else steady=0; fi
    # A few looks in a row: a loop that cannot start ends within seconds, and
    # between adam-loop's steps its window has no program for a moment.
    if [ "$steady" -ge 5 ]; then
      case "$state" in
        runs) echo "The cell $name is ready."; return ;;
        ended) why="the loop ended" ;;
      esac
    fi
    [ -n "$why" ] || [ "$SECONDS" -lt "$deadline" ] || why="the loop did not start within $seconds seconds"
    [ -n "$why" ] || sleep 1
  done
  {
    echo "The daemon's last lines:"
    docker logs --tail 15 "$name-daemon" 2>&1 || true
    echo "The loop's last lines:"
    docker exec "$name-loop" tmux capture-pane -p -t agent 2>/dev/null | grep -v '^[[:space:]]*$' | tail -n 15 || true
  } >&2
  die "the cell $name is not ready: $why."
}

# Stops and removes the container $1 where it is this cell's.
remove() {
  exists "$1" || return 0
  # Only a container on the cell's own network is the cell's: another
  # container may happen to carry the name.
  if ! in_cell "$1" "$name"; then
    warn "left the container $1 alone: it is not on the network $name, or that network is not one cell.sh made."
    return
  fi
  docker stop "$1" >/dev/null
  docker rm "$1" >/dev/null
  echo "Removed $1."
}

# Refuses, before anything is touched, when one of the names a swap uses is
# another container's.
only_ours() {
  local which
  for which in "$name-loop" "$name-daemon" "$name-loop-previous" "$name-daemon-previous"; do
    ! exists "$which" || in_cell "$which" "$name" \
      || die "the container $which is not on the network $name, or that network is not one cell.sh made."
  done
}

cmd_down() {
  parse "--name --keep" ${@+"$@"}
  no_arguments
  local which
  if [ "$keep" = 1 ]; then
    only_ours
    if exists "$name-loop-previous" || exists "$name-daemon-previous"; then
      die "containers of $name are set aside already. docs/cells.md says how to go back to them, settings first. Drop them with $0 forget --name $name."
    fi
    exists "$name-loop" && exists "$name-daemon" \
      || die "$name lacks a container, so there is no whole cell to set aside. $0 down --name $name removes what there is."
    for which in "$name-loop" "$name-daemon"; do
      docker stop "$which" >/dev/null
      docker rename "$which" "$which-previous"
      echo "Set $which aside."
    done
    return
  fi
  # The loop first, so that it does not call a daemon that is gone. The daemon
  # is given the time `up` set for it to write its browser profiles out.
  for which in "$name-loop" "$name-daemon" "$name-loop-previous" "$name-daemon-previous"; do
    remove "$which"
  done
  if has_network "$name"; then
    if ours "$name"; then
      docker network rm "$name" >/dev/null
      echo "Removed the network $name."
    else
      warn "left the network $name alone: cell.sh did not make it."
    fi
  fi
}

cmd_restore() {
  parse "--name --stopped" ${@+"$@"}
  no_arguments
  local which
  only_ours
  # `forget` drops the daemon first: then the new ones were chosen already.
  if exists "$name-loop-previous" && ! exists "$name-daemon-previous" && exists "$name-loop"; then
    die "the daemon that was set aside is gone. Drop the rest with $0 forget --name $name."
  fi
  for which in "$name-loop" "$name-daemon"; do
    if exists "$which-previous"; then
      remove "$which"
      docker rename "$which-previous" "$which"
    elif exists "$which"; then
      # Not set aside yet, or back already. Docker may still be at stopping it
      # for a `down --keep` that was cut off, and would do so after a start.
      docker stop "$which" >/dev/null
    fi
  done
  exists "$name-daemon" && exists "$name-loop" || die "$name lacks a container to go back to."
  if [ "$stopped" = 1 ]; then echo "$name-daemon and $name-loop are back."; return; fi
  docker start "$name-daemon" >/dev/null
  docker start "$name-loop" >/dev/null
  echo "Started $name-daemon and $name-loop as they were."
}

cmd_forget() {
  parse "--name" ${@+"$@"}
  no_arguments
  only_ours
  local which
  for which in "$name-daemon-previous" "$name-loop-previous"; do
    remove "$which"
    ! exists "$which" || die "the container $which is still there."
  done
}

case "${1:-}" in
  build) shift; cmd_build ${@+"$@"} ;;
  built) shift; cmd_built ${@+"$@"} ;;
  images) shift; cmd_images ${@+"$@"} ;;
  adam) shift; cmd_adam ${@+"$@"} ;;
  check) shift; cmd_check ${@+"$@"} ;;
  up) shift; cmd_up ${@+"$@"} ;;
  attach) shift; cmd_attach ${@+"$@"} ;;
  links) shift; cmd_links ${@+"$@"} ;;
  status) shift; cmd_status ${@+"$@"} ;;
  ready) shift; cmd_ready ${@+"$@"} ;;
  down) shift; cmd_down ${@+"$@"} ;;
  restore) shift; cmd_restore ${@+"$@"} ;;
  forget) shift; cmd_forget ${@+"$@"} ;;
  -h|--help|help) usage ;;
  *) usage >&2; exit 2 ;;
esac
