# check=skip=InvalidDefaultArgInFrom
# The daemon's container in a cell: the browser, a display for it, and Adam.
#
# Two stages. `adam-stock-browser` is a plain Debian with its Chromium, a virtual display
# and a window manager: everything a browser with a window needs, and nothing
# of Adam. `daemon` adds Adam to it. Built with BASE_IMAGE set, the second
# stage is put on that image instead and the first is not built at all: that
# is how a cell gets another browser. docs/browser.md, under "A browser of
# your own", says what such an image has to offer.
#
# Build it with `./cell.sh build`; the context is the repository root. It is
# built for the machine's own architecture, unless ADAM_DAEMON_PLATFORM names
# another for a base image that needs it.

# The stages' names are ones no image is likely to have: an image of the same
# name as a stage would be taken for the stage.
ARG BASE_IMAGE=adam-stock-browser
ARG DEBIAN_IMAGE=debian:trixie-20261123-slim
ARG UV_IMAGE=ghcr.io/astral-sh/uv:0.13.1

FROM ${UV_IMAGE} AS adam-uv

FROM ${DEBIAN_IMAGE} AS adam-stock-browser
# Fonts for the scripts a page may be written in, and for emoji: the browser
# draws what a person sees when the agent calls for one.
RUN apt-get update \
 && DEBIAN_FRONTEND=noninteractive apt-get install --yes --no-install-recommends \
      ca-certificates chromium fonts-liberation fonts-noto-cjk \
      fonts-noto-color-emoji fonts-noto-core openbox procps tini xvfb \
 && rm -rf /var/lib/apt/lists/*
COPY deploy/cell/adam-display /usr/local/bin/adam-display
# uid 1000, as in the loop's image: both write the same workspace/.
RUN useradd --create-home --uid 1000 --user-group --shell /bin/bash adam
# The screen is larger than any window Adam opens by default; `[browser]
# window_size` in adam.toml has to fit into it.
ENV ADAM_CHROME=/usr/bin/chromium \
    ADAM_SCREEN=1920x1080x24 \
    DISPLAY=:99 \
    LANG=C.UTF-8
USER adam
WORKDIR /home/adam
# tini reaps what the browser leaves behind and passes a stop signal to the
# command alone, which adam-display puts in its own place.
ENTRYPOINT ["/usr/bin/tini", "--", "/usr/local/bin/adam-display"]

FROM ${BASE_IMAGE} AS adam-daemon
USER root
# A folder of its own, whatever the image underneath keeps in /opt.
WORKDIR /opt/adam-daemon/source
COPY pyproject.toml uv.lock README.md LICENSE .python-version ./
COPY src src
# uv is only borrowed for this step: it fetches the Python that .python-version
# names and installs Adam with the locked dependencies, and stays out of the image.
RUN --mount=from=adam-uv,source=/uv,target=/usr/local/bin/uv \
    UV_PYTHON_INSTALL_DIR=/opt/adam-daemon/python \
    UV_PROJECT_ENVIRONMENT=/opt/adam-daemon/venv \
    uv sync --frozen --no-dev --no-editable --no-cache --compile-bytecode
COPY deploy/cell/preflight.py /opt/adam-daemon/preflight.py
ENV PATH=/opt/adam-daemon/venv/bin:$PATH
# Never root at run time: the cell's folders are this user's.
USER 1000:1000
WORKDIR /home/adam
# No command of its own: `cell.sh up` gives it the daemon's, for the cell's
# home, and `cell.sh adam` runs the adam command without the display.
CMD []
