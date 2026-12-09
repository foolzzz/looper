# syntax=docker/dockerfile:1.7

# Multi-stage build for the Looper base image.
# The runtime image preinstalls pinned Codex, DSH (with Node.js), and Grok.
# Claude Code and agy are not copied into any layer; the container entrypoint
# installs them on first start into a persistent volume.
# No Docker CLI or daemon/socket configuration, and no login state.
#
# Targets:
#   wheel   - exports exactly one .whl and its .sha256 file
#   runtime - non-root (10001:10001) runtime image consuming that wheel
#
# Base images are pinned by multi-arch OCI index digest (linux/amd64 + linux/arm64).
# Build args carry public OCI metadata only — never pass secrets via ARG.
# If a future build step ever needs a credential, use a BuildKit secret mount
# (RUN --mount=type=secret,...) so it never enters image history, labels or layers.

# --- Stage 1: build the web dashboard via the repository's staging script ---
# Tag: node:24-bookworm-slim (multi-arch OCI index digest)
FROM --platform=$BUILDPLATFORM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS web-builder

WORKDIR /src

# web/vite.config.ts runs `python3 looper/components.py` at closeBundle to
# write looper/web/dashboard/.source-fingerprint (requires Python 3.11+ tomllib).
RUN apt-get update \
    && apt-get install -y --no-install-recommends python3 \
    && rm -rf /var/lib/apt/lists/*

COPY scripts/stage-dashboard.sh /src/scripts/stage-dashboard.sh
COPY looper/components.py looper/components.toml /src/looper/
COPY web /src/web

RUN --mount=type=cache,target=/root/.npm \
    scripts/stage-dashboard.sh

# --- Stage 2: extract runtime dependency list for layer caching ---
# Tag: python:3.11-slim-bookworm (multi-arch OCI index digest)
FROM --platform=$BUILDPLATFORM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS deps-spec

RUN --mount=type=bind,source=pyproject.toml,target=/tmp/pyproject.toml \
    python -c 'import tomllib; print("\n".join(tomllib.load(open("/tmp/pyproject.toml", "rb"))["project"]["dependencies"]))' \
    > /requirements.txt

# --- Stage 3: target-architecture uv binary (build-time mount only; not in final image) ---
# Tag: python:3.11-slim-bookworm (multi-arch OCI index digest)
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS uv-tools

RUN --mount=type=cache,target=/root/.cache/pip \
    set -eu \
    && python -m pip install --disable-pip-version-check uv==0.13.13 \
    && uv_bin="$(python -c 'import shutil, uv; print(getattr(uv, "find_uv_bin", lambda: shutil.which("uv"))())')" \
    && install -m 0755 "$uv_bin" /uv \
    && python -c 'import pathlib; assert pathlib.Path("/uv").read_bytes()[:4] == b"\x7fELF", "expected standalone ELF uv binary"'

# --- Stage 4: build the wheel using the same uv command as release.yml ---
# Tag: python:3.11-slim-bookworm (multi-arch OCI index digest)
FROM --platform=$BUILDPLATFORM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS wheel-builder

WORKDIR /src

RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --disable-pip-version-check uv==0.13.13

COPY pyproject.toml setup.py README.md LICENSE NOTICE LICENSE-MIT /src/
COPY looper /src/looper
COPY runners /src/runners
COPY --from=web-builder /src/looper/web/dashboard /src/looper/web/dashboard

ARG DEPS_EXCLUDE_NEWER=""
RUN --mount=type=cache,target=/root/.cache/uv \
    set -eu \
    && test -n "${DEPS_EXCLUDE_NEWER}" \
    && uv build --wheel --exclude-newer "${DEPS_EXCLUDE_NEWER}" --out-dir /out \
    && rm -f /out/.gitignore \
    && set -- /out/looper-*.whl \
    && test "$#" -eq 1 && test -f "$1" \
    && cd /out \
    && whl="$(basename "$1")" \
    && sha256sum "$whl" > "${whl}.sha256"

# --- Stage 5: wheel export target (exactly one .whl + its .sha256) ---
FROM scratch AS wheel
COPY --from=wheel-builder /out/looper-*.whl /out/looper-*.whl.sha256 /

# --- Stage 6: extract PostgreSQL 16 client tools (pg_dump / pg_restore) ---
# Tag: postgres:16-bookworm (multi-arch OCI index digest)
FROM postgres:16-bookworm@sha256:cd0e9518bda5f2ea667ff84d22795d089720c883f288e215d97ce57437e8ef37 AS pg-client

RUN set -eu \
    && mkdir -p /pg-export/bin /pg-export/lib \
    && cp -a /usr/lib/postgresql/16/bin/pg_dump /usr/lib/postgresql/16/bin/pg_restore /pg-export/bin/ \
    && cp -a /usr/lib/*/libpq.so.5* /pg-export/lib/

# --- Stage 6b: pinned Codex, DSH, and Grok for the target architecture ---
# Tag: node:24-bookworm-slim (multi-arch OCI index digest). This stage follows
# the target platform, not the build platform, so Node and the CLI binaries
# match the runtime image. Claude Code and agy are not installed in this stage.
FROM node:24-bookworm-slim@sha256:f3690d9da7fcdea20facb2f14f08cbd0f6e442164d8b4bae44f11e850597b48f AS bundled-clis

ARG TARGETARCH
RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates python3 tar gzip \
    && rm -rf /var/lib/apt/lists/*

COPY docker/agent-clis.json /tmp/agent-clis/agent-clis.json
COPY docker/install_agent_clis.py /tmp/agent-clis/install_agent_clis.py
COPY docker/licenses /tmp/agent-clis/licenses

RUN set -eu \
    && LOOPER_REQUIRE_NODE_LICENSE=1 python3 /tmp/agent-clis/install_agent_clis.py \
        --bundled --arch "$TARGETARCH" \
        --manifest /tmp/agent-clis/agent-clis.json \
        --licenses /tmp/agent-clis/licenses \
    && rm -rf /tmp/agent-clis /root/.npm /opt/.npm-cache-looper \
    && test -x /opt/codex/bin/codex \
    && test -x /usr/local/bin/grok \
    && test -x /opt/looper-dsh/bin/dsh \
    && test -s /usr/share/licenses/codex/LICENSE \
    && test -s /usr/share/licenses/grok/LICENSE \
    && test -s /usr/share/licenses/grok/THIRD-PARTY-NOTICES \
    && test -s /usr/share/licenses/dsh/LICENSE \
    && test -s /usr/share/licenses/node/LICENSE \
    && test ! -e /usr/local/bin/claude \
    && test ! -e /usr/local/bin/agy

# --- Stage 7: non-root runtime image ---
# Tag: python:3.11-slim-bookworm (multi-arch OCI index digest)
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS runtime

ENV TZ=UTC \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# System runtime dependencies: CA certificates, git, ps for process cleanup, tzdata, and shared libraries
# needed by PostgreSQL 16 pg_dump / pg_restore (libpq.so.5 is copied from pg-client).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        git \
        libstdc++6 \
        procps \
        tzdata \
        libgssapi-krb5-2 \
        libldap-2.5-0 \
        liblz4-1 \
        libzstd1 \
    && rm -rf /var/lib/apt/lists/*

COPY --from=pg-client /pg-export/bin/ /usr/local/bin/
COPY --from=pg-client /pg-export/lib/ /usr/local/lib/

RUN set -eu \
    && ldconfig \
    && ! ldd /usr/local/bin/pg_dump /usr/local/bin/pg_restore | grep -q 'not found'

COPY --from=bundled-clis /usr/local/bin/node /usr/local/bin/node
COPY --from=bundled-clis /usr/local/bin/grok /usr/local/bin/grok
COPY --from=bundled-clis /opt/codex /opt/codex
COPY --from=bundled-clis /opt/looper-dsh /opt/looper-dsh
COPY --from=bundled-clis /usr/share/licenses/codex /usr/share/licenses/codex
COPY --from=bundled-clis /usr/share/licenses/grok /usr/share/licenses/grok
COPY --from=bundled-clis /usr/share/licenses/dsh /usr/share/licenses/dsh
COPY --from=bundled-clis /usr/share/licenses/node /usr/share/licenses/node

RUN set -eu \
    && ln -sfn /opt/codex/bin/codex /usr/local/bin/codex \
    && ln -sfn /opt/looper-dsh/bin/dsh /usr/local/bin/dsh \
    && test -x /usr/local/bin/node \
    && test -x /usr/local/bin/codex \
    && test -x /usr/local/bin/grok \
    && test -x /opt/looper-dsh/bin/dsh \
    && test ! -e /usr/local/bin/claude \
    && test ! -e /usr/local/bin/agy \
    && ! ldd /usr/local/bin/node | grep -q 'not found'

# Install Python dependencies as their own cached layer before the wheel.
# DEPS_EXCLUDE_NEWER (the source commit's committer timestamp) is part of this
# layer's cache key and bounds resolution so warm and cold builds resolve the
# same package set without committing a generated lock file.
ARG DEPS_EXCLUDE_NEWER=""
RUN --mount=type=bind,from=deps-spec,source=/requirements.txt,target=/tmp/requirements.txt,readonly \
    --mount=type=bind,from=uv-tools,source=/uv,target=/usr/local/bin/uv,readonly \
    --mount=type=cache,target=/root/.cache/uv \
    set -eu \
    && test -n "${DEPS_EXCLUDE_NEWER}" \
    && uv pip install --system --cache-dir /root/.cache/uv --exclude-newer "${DEPS_EXCLUDE_NEWER}" -r /tmp/requirements.txt \
    && install -d -m 0755 /usr/share/looper \
    && uv pip freeze --system --exclude-editable --no-cache | LC_ALL=C sort > /usr/share/looper/requirements.resolved.txt \
    && test -s /usr/share/looper/requirements.resolved.txt \
    && chmod 0644 /usr/share/looper/requirements.resolved.txt

# Fixed non-root user/group 10001 and owned runtime directory.
RUN groupadd --gid 10001 looper \
    && useradd --uid 10001 --gid 10001 --home-dir /home/looper --shell /usr/sbin/nologin --create-home looper \
    && install -d -o 10001 -g 10001 -m 0750 /var/lib/looper \
    && install -d -o 10001 -g 10001 -m 0750 /var/lib/looper-agent-clis /var/lib/looper-agent-clis/bin \
    && install -d -o 10001 -g 10001 -m 0750 /home/looper/.grok \
    && printf '%s\n' '[cli]' 'auto_update = false' > /home/looper/.grok/config.toml \
    && chown 10001:10001 /home/looper/.grok/config.toml \
    && chmod 0644 /home/looper/.grok/config.toml \
    && test ! -e /home/looper/.grok/auth.json

# Install the exact exported wheel (--no-deps) from a read-only build mount so
# neither the wheel nor build caches remain in any layer. Override the `wheel`
# stage with `--build-context wheel=<dir>` to guarantee byte identity with an
# externally exported wheel.
RUN --mount=type=bind,from=wheel,source=/,target=/tmp/wheel,readonly \
    set -eu \
    && set -- /tmp/wheel/looper-*.whl \
    && test "$#" -eq 1 && test -f "$1" \
    && if [ -f "${1}.sha256" ]; then (cd /tmp/wheel && sha256sum -c "$(basename "${1}.sha256")"); fi \
    && pip install --disable-pip-version-check --no-cache-dir --no-compile --no-deps "$1" \
    && pip check \
    && install -d -m 0755 /usr/share/looper \
    && (cd /tmp/wheel && sha256sum "$(basename "$1")") > /usr/share/looper/wheel.sha256 \
    && chmod 0644 /usr/share/looper/wheel.sha256

# Build args carry public OCI metadata only — never pass secrets via ARG.
# If a future build step ever needs a credential, use a BuildKit secret mount
# (RUN --mount=type=secret,...) so it never enters image history, labels or layers.
ARG LOOPER_SOURCE="https://github.com/foolzzz/looper"
ARG LOOPER_REVISION=""
ARG LOOPER_VERSION=""
ARG LOOPER_LICENSES="Apache-2.0"
ARG LOOPER_DESCRIPTION="A self-hosted three-tier multi-agent system with a real-time web dashboard."

LABEL org.opencontainers.image.source="${LOOPER_SOURCE}" \
      org.opencontainers.image.revision="${LOOPER_REVISION}" \
      org.opencontainers.image.version="${LOOPER_VERSION}" \
      org.opencontainers.image.licenses="${LOOPER_LICENSES}" \
      org.opencontainers.image.description="${LOOPER_DESCRIPTION}"

COPY docker/agent-clis.json /usr/share/looper/agent-clis.json
COPY docker/install_agent_clis.py /usr/local/lib/looper-docker/install_agent_clis.py
COPY docker/container-entrypoint.sh /usr/local/bin/looper-container-entrypoint
RUN chmod 0755 /usr/local/bin/looper-container-entrypoint \
    && chmod 0644 /usr/share/looper/agent-clis.json /usr/local/lib/looper-docker/install_agent_clis.py

USER 10001:10001
WORKDIR /var/lib/looper
ENV LOOPER_CONTAINER=1 \
    PATH="/var/lib/looper-agent-clis/bin:${PATH}" \
    LOOPER_INSTALL_CLAUDE_CODE=1 \
    LOOPER_INSTALL_AGY=1 \
    DISABLE_UPDATES=1 \
    DISABLE_AUTOUPDATER=1

ENTRYPOINT ["/usr/local/bin/looper-container-entrypoint"]
CMD ["serve", "--runtime-root", "/var/lib/looper"]
