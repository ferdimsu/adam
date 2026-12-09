# The daemon container's system-call filter

`cell.sh up` starts the daemon's container with `chrome.json` as its seccomp
filter. It is Docker's default filter plus one rule that lets the browser's
own sandbox make its namespaces; `generate.py` says exactly what and why, and
writes the file:

    python3 deploy/cell/seccomp/generate.py

| File | What it is |
|---|---|
| `chrome.json` | the filter a cell uses; written by `generate.py`, not by hand |
| `generate.py` | adds the one rule to Docker's default |
| `docker-default-v28.0.1.json` | Docker's default filter, unchanged, from the Moby project at engine version 28.0.1 (`profiles/seccomp/default.json`), under the Apache License 2.0 |
| `LICENSE`, `NOTICE` | the Moby project's license and notice, as of the same version |

The two JSON files are the Moby project's work, under the Apache License
2.0, not under this repository's MIT license: `docker-default-v28.0.1.json`
as published, and `chrome.json` as a modified version of it, with the one
rule `generate.py` adds. `LICENSE` and `NOTICE` here are theirs.

To take a newer default: put Docker's file beside the old one under its
version, point `DEFAULT_BASE` in `generate.py` at it, run the script, and read
the difference in `chrome.json`.

Another filter for one cell: `cell.sh up --seccomp FILE`.
