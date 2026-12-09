#!/usr/bin/env python3
"""Write chrome.json, the system-call filter of a cell's daemon container.

    python3 deploy/cell/seccomp/generate.py [--base FILE] [--out FILE]

The daemon's container runs the browser, and it runs with this filter in
place of Docker's default, never without one. It is Docker's default filter,
unchanged, plus one rule:

  clone, unshare  allowed with any flags, so that the browser's own sandbox
                  can make the user, process and network namespaces it keeps
                  its renderers and other child processes in.

Docker's default allows those two calls with namespace flags only to a
container that holds CAP_SYS_ADMIN, which would give the container far more
than a browser needs. Everything else Docker's default refuses stays refused:
mount, setns, keyctl, bpf, clone3 (the C library falls back to clone), loading
kernel modules, and so on. A new user namespace gives a process capabilities
inside that namespace only; calls Docker allows by the container's own
capabilities (mount, for one) are still refused by this filter.

The base file is Docker's filter as its engine ships it, kept beside this
script under the engine's version, so that taking a newer one is a change
that can be read. Standard library only.
"""

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_BASE = HERE / "docker-default-v28.0.1.json"
DEFAULT_OUT = HERE / "chrome.json"

BROWSER_RULE = {
    "names": ["clone", "unshare"],
    "action": "SCMP_ACT_ALLOW",
    "comment": "Adam: the browser's sandbox makes user, process and network "
    "namespaces (see deploy/cell/seccomp/generate.py)",
}


def build(base: dict) -> dict:
    """Docker's filter `base` with the browser's rule added, as a new object."""
    profile = json.loads(json.dumps(base))
    if profile.get("defaultAction") != "SCMP_ACT_ERRNO":
        sys.exit("the base filter does not refuse by default; nothing written")
    profile["syscalls"].append(BROWSER_RULE)
    return profile


def main() -> None:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--base", type=Path, default=DEFAULT_BASE, help="Docker's default filter")
    parser.add_argument("--out", type=Path, default=DEFAULT_OUT, help="where to write the filter")
    args = parser.parse_args()
    profile = build(json.loads(args.base.read_text(encoding="utf-8")))
    args.out.write_text(json.dumps(profile, indent=1) + "\n", encoding="utf-8")
    print(f"wrote {args.out} from {args.base}")


if __name__ == "__main__":
    main()
