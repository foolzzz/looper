# syntax=docker/dockerfile:1.7
ARG LOOPER_BASE=looper:local
FROM ${LOOPER_BASE}

USER 0:0
ARG TARGETARCH
ARG CLAUDE_VERSION=2.1.332

# SHA-256 values from the versioned Anthropic release manifest.
RUN python - <<'PY'
import hashlib
import os
from pathlib import Path
import shutil
from urllib.request import urlopen

platform, expected = {
    "amd64": ("linux-x64", "a2df1f41bb00250992926420d0063f89b127cb81abdd284dbefb80c50ff1d026"),
    "arm64": ("linux-arm64", "50c305fcb8912851ce774429131d94ed6f84edbe3d8d0ed7a59dade5d893acc0"),
}[os.environ["TARGETARCH"]]
version = os.environ["CLAUDE_VERSION"]
releases = "https://storage.googleapis.com/claude-code-dist-86c565f3-f756-42ad-8dfa-d59b1c096819/claude-code-releases"
binary = Path("/usr/local/bin/claude")
with urlopen(f"{releases}/{version}/{platform}/claude", timeout=60) as response, binary.open("wb") as output:
    shutil.copyfileobj(response, output)
with binary.open("rb") as source:
    actual = hashlib.file_digest(source, "sha256").hexdigest()
if actual != expected:
    raise SystemExit(f"Claude Code SHA-256 mismatch for {platform}")
binary.chmod(0o755)
PY

ENV CLAUDE_CONFIG_DIR=/var/lib/looper-cli/claude \
    DISABLE_AUTOUPDATER=1
RUN install -d -o 10001 -g 10001 -m 0700 "$CLAUDE_CONFIG_DIR"
USER 10001:10001
