FROM python:3.12-slim-trixie

ARG BACKYARD_TARGET_UID=1000
ARG BACKYARD_TARGET_GID=1000

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        build-essential \
        ca-certificates \
        chromium \
        curl \
        git \
        iproute2 \
        lsof \
        openssh-server \
        procps \
        fonts-liberation \
        libasound2 \
        libatk-bridge2.0-0 \
        libatk1.0-0 \
        libatspi2.0-0 \
        libcairo2 \
        libcups2 \
        libdbus-1-3 \
        libgbm1 \
        libglib2.0-0 \
        libnspr4 \
        libnss3 \
        libpango-1.0-0 \
        libx11-6 \
        libxcomposite1 \
        libxdamage1 \
        libxext6 \
        libxfixes3 \
        libxkbcommon0 \
        libxrandr2 \
        libxcb1 \
    && rm -rf /var/lib/apt/lists/*

RUN python -m pip install --no-cache-dir uv

COPY --from=node:22-bookworm-slim /usr/local/bin/node /usr/local/bin/node
COPY --from=node:22-bookworm-slim /usr/local/lib/node_modules/npm /usr/local/lib/node_modules/npm
RUN ln -s ../lib/node_modules/npm/bin/npm-cli.js /usr/local/bin/npm \
    && ln -s ../lib/node_modules/npm/bin/npx-cli.js /usr/local/bin/npx
COPY --from=oven/bun:1.3.11 /usr/local/bin/bun /usr/local/bin/bun

RUN groupadd --gid "${BACKYARD_TARGET_GID}" backyard \
    && useradd --uid "${BACKYARD_TARGET_UID}" --gid "${BACKYARD_TARGET_GID}" \
        --create-home --home-dir /home/backyard --shell /bin/bash backyard \
    && passwd -d backyard \
    && mkdir -p /run/sshd /opt/backyard-dev/repository /opt/backyard-dev/artifacts /opt/backyard-dev/ssh

COPY entrypoint.sh /usr/local/bin/backyard-development-target-entrypoint
RUN chmod 755 /usr/local/bin/backyard-development-target-entrypoint \
    && printf '%s\n' \
        '#!/bin/sh' \
        'set -eu' \
        'repository=/opt/backyard-dev/repository' \
        'manifest="$repository/out/development-runtime/runtime-manifest.json"' \
        'test -f "$manifest" || { echo "backyard: 开发 runtime manifest 尚未生成，请先启动 development profile" >&2; exit 1; }' \
        'export BACKYARD_RUNTIME_MANIFEST="$manifest"' \
        'export BACKYARD_HOME="${BACKYARD_HOME:-/home/backyard/.backyard-dev}"' \
        'exec node "$repository/packages/launcher/bin/bkyd.mjs" "$@"' \
        > /usr/local/bin/backyard \
    && chmod 755 /usr/local/bin/backyard

WORKDIR /opt/backyard-dev/repository
EXPOSE 22 8011 8013 8016
ENTRYPOINT ["/usr/local/bin/backyard-development-target-entrypoint"]
