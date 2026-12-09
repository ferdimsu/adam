# The loop's container in a cell: where the agent loop runs, and what limits it.
#
# A plain Debian with what an agent's shell needs, the two agent loops Adam
# can run (Claude Code and Codex, official and unmodified, at the versions
# below), and Adam, whose `adam run --contained` starts them. Nothing here
# limits the agent by itself: `cell.sh up` starts this image without
# privileges, with the agent home read-only but for wiki/ and workspace/, and
# without the daemon's state. docs/cells.md says why.
#
# Build it with `./cell.sh build`; the context is the repository root. It is
# built for the machine's own architecture.

ARG BASE_IMAGE=debian:trixie-20261123-slim
ARG NODE_IMAGE=node:24.23.0-trixie-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.1

FROM ${NODE_IMAGE} AS node
FROM ${UV_IMAGE} AS uv

FROM ${BASE_IMAGE}
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends \
      bash-completion build-essential ca-certificates curl git jq less \
      ncurses-term openssh-client procps python3 python3-venv ripgrep rsync \
      tini tmux unzip wget zip \
 && rm -rf /var/lib/apt/lists/*

# Node.js from its official image (Claude Code's npm package needs 22 or
# later; Debian's is older), and uv, which stays: the agent's shell uses both.
COPY --from=node /usr/local/bin/node /usr/local/bin/node
COPY --from=node /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
COPY --from=uv /uv /uvx /usr/local/bin/
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
 && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx

# The loops, under /usr/local: the user's home is a volume and would hide them.
# The image decides their versions, and they do not update themselves (see
# DISABLE_AUTOUPDATER below). Claude Code's own install script puts its native
# program in place.
ARG CLAUDE_CODE_VERSION=2.1.335
ARG CODEX_VERSION=0.173.0
RUN npm install --global --no-fund --no-audit --allow-scripts=@anthropic-ai/claude-code \
      "@anthropic-ai/claude-code@${CLAUDE_CODE_VERSION}" \
      "@openai/codex@${CODEX_VERSION}" \
 && npm cache clean --force

# Adam, as the daemon's image installs it: the Python that .python-version
# names and the locked dependencies, in a folder of its own outside the home.
# Only the command is put on the PATH, so that python3 stays Debian's.
WORKDIR /opt/adam/source
COPY pyproject.toml uv.lock README.md LICENSE .python-version ./
COPY src src
RUN UV_PYTHON_INSTALL_DIR=/opt/adam/python \
    UV_PROJECT_ENVIRONMENT=/opt/adam/venv \
    uv sync --frozen --no-dev --no-editable --no-cache --compile-bytecode \
 && ln -s /opt/adam/venv/bin/adam /usr/local/bin/adam

COPY deploy/cell/tmux.conf /etc/tmux.conf
COPY deploy/cell/adam-session deploy/cell/adam-loop /usr/local/bin/

# uid 1000, as in the daemon's image: both write the same workspace/. Never
# root at run time; Claude Code refuses to run without asking as root.
RUN useradd --create-home --uid 1000 --user-group --shell /bin/bash adam
ENV DISABLE_AUTOUPDATER=1 \
    TERM=xterm-256color \
    LANG=C.UTF-8 \
    SHELL=/bin/bash
USER adam
WORKDIR /home/adam

# tini stops and reaps; adam-session keeps the tmux session `agent`, whose
# window runs adam-loop, and the container lives as long as that session. The
# command's arguments go to the loop.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/adam-session"]
CMD []
