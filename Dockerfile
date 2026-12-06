# syntax=docker/dockerfile:1.7

# Multi-stage build for the Looper base image (Python/API path only; no agent
# CLIs, no Node at runtime, no Docker CLI or daemon/socket configuration).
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

# --- Stage 7: non-root runtime image ---
# Tag: python:3.11-slim-bookworm (multi-arch OCI index digest)
FROM python:3.11-slim-bookworm@sha256:ef56ae98435cc40d8a27020b0b32a9941515acd5840f0fba34858bb34dd362d1 AS runtime

ENV TZ=UTC \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# System runtime dependencies: CA certificates, git, tzdata, and shared libraries
# needed by PostgreSQL 16 pg_dump / pg_restore (libpq.so.5 is copied from pg-client).
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        git \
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
    && install -d -o 10001 -g 10001 -m 0750 /var/lib/looper

# Install the exact exported wheel (--no-deps) from a read-only build mount so
# neither the wheel nor build caches remain in any layer. Override the `wheel`
# stage with `--build-context wheel=<dir>` to guarantee byte identity with an
# externally exported wheel.
RUN --mount=type=bind,from=wheel,source=/,target=/tmp/wheel,readonly \
    set -eu \
    && set -- /tmp/wheel/looper-*.whl \
    && test "$#" -eq 1 && test -f "$1" \
    && if [ -f "${1}.sha256" ]; then (cd /tmp/wheel && sha256sum -c "$(basename "${1}.sha256")"); fi \
    && whl_name="$(basename "$1")" \
    && mkdir -p /tmp/wheel-mutation \
    && cp "$1" "/tmp/wheel-mutation/${whl_name}" \
    && python -c 'import sys, zipfile; zf = zipfile.ZipFile(sys.argv[1], "a"); zf.comment = b"ci-negative-control-mutation"; zf.close()' "/tmp/wheel-mutation/${whl_name}" \
    && pip install --disable-pip-version-check --no-cache-dir --no-compile --no-deps "/tmp/wheel-mutation/${whl_name}" \
    && pip check \
    && install -d -m 0755 /usr/share/looper \
    && (cd /tmp/wheel-mutation && sha256sum "${whl_name}") > /usr/share/looper/wheel.sha256 \
    && chmod 0644 /usr/share/looper/wheel.sha256 \
    && rm -rf /tmp/wheel-mutation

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

RUN printf '%s\n' 'ghp_AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA' > /var/lib/looper/fixture.txt

WORKDIR /var/lib/looper

ENTRYPOINT ["looper"]
CMD ["serve", "--runtime-root", "/var/lib/looper"]
