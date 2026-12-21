#!/usr/bin/env bash
# Link the operator command to this checkout. The agent itself runs in Docker.
set -euo pipefail

die() { echo "install.sh: $*" >&2; exit 1; }
usage="Usage: ./install.sh [--bin-dir DIR]"
if [ "$#" -eq 0 ]; then
  if [ "$EUID" -eq 0 ]; then bin=/usr/local/bin; else bin="$HOME/.local/bin"; fi
elif [ "$1" = --help ] || [ "$1" = -h ]; then
  echo "$usage"
  echo "Default: /usr/local/bin as root, ~/.local/bin otherwise."
  exit 0
elif [ "$1" = --bin-dir ] && [ "$#" -eq 2 ] && [ -n "$2" ]; then
  bin="$2"
else
  die "$usage"
fi

root="$(cd "$(dirname "$0")" && pwd -P)"
cli="$root/deploy/agents.py"
[ -f "$cli" ] && [ -x "$cli" ] || die "missing executable $cli. Run this from an Adam checkout."
command -v python3 >/dev/null && python3 -I -c 'import sys; sys.exit(sys.version_info < (3, 11))' \
  || die "install Python 3.11 or newer as python3 on PATH, then run this again."
command -v docker >/dev/null || die "install Docker first, then run this again."
docker info >/dev/null 2>&1 || die "start Docker and check that 'docker info' works for this user."

mkdir -p -- "$bin"
target="$bin/adam"
if [ -e "$target" ] || [ -L "$target" ]; then
  [ -L "$target" ] && [ "$target" -ef "$cli" ] \
    || die "$target already exists. Choose another --bin-dir."
else
  ln -s -- "$cli" "$target"
fi

echo "Linked $target to $cli. Keep this checkout in place."
if [ "$(command -v adam || true)" -ef "$cli" ]; then
  echo "Next: adam create one"
else
  echo "Put $bin first on PATH to use this adam."
  printf 'Next: %q create one\n' "$target"
fi
