# recall server — Cloudflare Containers image (also runs anywhere Docker does)
FROM python:3.12-slim

# Claude Code CLI for the server's LLM calls (`claude -p` with
# CLAUDE_CODE_OAUTH_TOKEN, see recall_pipeline/llm.py). Pinned: the native
# binary is fetched by exact version and checked against the sha256 from that
# release's manifest.json; the auto-updater stays off so it never drifts.
ARG CLAUDE_CODE_VERSION=2.1.300
ARG TARGETARCH
RUN set -eu; \
    case "${TARGETARCH:-amd64}" in \
      amd64) platform=linux-x64; sha256=674deba0bba9aee479f4503c438b49303b6fdd304b9a471b14977aaec5215453 ;; \
      arm64) platform=linux-arm64; sha256=ae2295ae2da156936bf5831ab01971ce924d0c9a0af174e28d96fffa8d5fa0a6 ;; \
    esac; \
    python -c "import sys, urllib.request; urllib.request.urlretrieve(sys.argv[1], sys.argv[2])" \
      "https://downloads.claude.ai/claude-code-releases/${CLAUDE_CODE_VERSION}/${platform}/claude" \
      /usr/local/bin/claude; \
    echo "${sha256}  /usr/local/bin/claude" | sha256sum -c -; \
    chmod 755 /usr/local/bin/claude
ENV DISABLE_AUTOUPDATER=1

WORKDIR /app
COPY pyproject.toml ./
COPY recall_pipeline ./recall_pipeline
COPY recall_server ./recall_server
RUN pip install --no-cache-dir ".[r2]"

# Container disk is ephemeral — R2 (RECALL_R2_* env) is the durable layer.
ENV RECALL_DATA_ROOT=/data
EXPOSE 8300
CMD ["uvicorn", "recall_server.app:app", "--host", "0.0.0.0", "--port", "8300"]
