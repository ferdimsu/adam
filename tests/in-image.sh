#!/usr/bin/env bash
# Runs the tests on Linux inside the daemon's image: on its virtual display,
# with Debian's Chromium and the browser's own sandbox. Build the image first
# (deploy/cell/cell.sh build). The image brings Python and the dependencies;
# Adam itself and the tests are taken from this checkout.
#
#   tests/in-image.sh                      every test
#   tests/in-image.sh test_vault           one module
#
# Many tests drive a real browser and wait for it, and on a slow or busy
# machine a few of them run out of time. So when every test is run and no
# more than RETRY_AT_MOST fail, the failed ones are run once more, alone, and
# only those that fail again count. Both runs are printed.
#
# ADAM_IMAGE names another daemon image to run them in.

set -euo pipefail

root="$(cd "$(dirname "$0")/.." && pwd)"
image="$("$root/deploy/cell/cell.sh" images | head -n 1)"

# The checkout is mounted read-only and copied, so that nothing the tests
# write lands in it.
exec docker run --rm --shm-size 2g --tmpfs /tmp:exec,mode=1777,size=4g \
  --security-opt "seccomp=$root/deploy/cell/seccomp/chrome.json" \
  --env "RETRY_AT_MOST=${RETRY_AT_MOST:-10}" \
  --volume "$root:/src:ro" "$image" \
  bash -c '
    set -eu
    mkdir /tmp/adam
    cd /src
    tar --exclude=__pycache__ -cf - ./* .python-version | tar -xf - -C /tmp/adam
    cd /tmp/adam
    export PYTHONPATH=/tmp/adam/src:/tmp/adam/tests
    if [ $# -gt 0 ]; then exec python -m unittest "$@"; fi

    log=/tmp/suite.log
    set +e
    python -m unittest discover -s tests 2>&1 | tee "$log"
    status=${PIPESTATUS[0]}
    set -e
    [ "$status" -ne 0 ] || exit 0

    # unittest names each as "FAIL: test_name (module.Class.test_name)", or
    # "ERROR: setUpClass (module.Class)" for a whole class.
    failed=$(sed -n -E "s/^(FAIL|ERROR): [^ ]+ \(([A-Za-z0-9_.]+)\)$/\2/p" "$log" | sort -u)
    count=$(printf "%s\n" "$failed" | grep -c . || true)
    if [ "$count" -eq 0 ]; then
      echo "in-image: the run failed, and no failed test could be named." >&2
      exit "$status"
    fi
    if [ "$count" -gt "$RETRY_AT_MOST" ]; then
      echo "in-image: $count failed, more than $RETRY_AT_MOST: none is run again." >&2
      exit "$status"
    fi
    echo
    echo "in-image: $count failed; running them once more, alone:"
    printf "  %s\n" $failed
    exec python -m unittest $failed
  ' bash "$@"
