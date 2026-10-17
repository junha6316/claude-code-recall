# -*- coding: utf-8 -*-
"""LLM backend for pipeline summaries.

Replaces BOTH local run_claude copies (work-timeline.py:264-289 and
work-timeline-rollup.py:85-105 — the review found they are separate
implementations, not one choke point).

Two backends, picked per call:
  - CLAUDE_CODE_OAUTH_TOKEN set → headless Claude Code (`claude -p`, binary
    from RECALL_CLAUDE_BIN or PATH), authenticated with a `claude setup-token`
    subscription token. Tools are disabled and nothing is persisted, so a call
    is a plain prompt → text completion.
  - otherwise → Anthropic API via the SDK (ANTHROPIC_API_KEY).

Errors raise LLMError — callers decide whether to stop the cursor (timeline,
threads) or skip and retry next run (consolidate synthesis).
"""
import os
import json
import subprocess

import anthropic

_client = None

# Optional pre-call hook — the server's build worker installs a per-tenant
# budget check here (raises LLMError when the daily cap is hit, which stops
# the cursor exactly like any other LLM failure and resumes next run/day).
# Phase 1 runs builds one-at-a-time, so a module-level hook is sufficient.
before_call = None


class LLMError(RuntimeError):
    pass


class BudgetExceeded(LLMError):
    """Raised by a before_call budget hook — inherits LLMError so every
    pipeline stage treats it as a retryable stop, not a crash."""


_CLI_DROP_ENV = ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_BASE_URL")


def _oauth_token():
    return os.environ.get("CLAUDE_CODE_OAUTH_TOKEN")


def require_backend():
    """Raise LLMError when neither backend has credentials. Callers that would
    otherwise do work before their first complete() (the timeline advances its
    cursor through empty buckets) check this first, so a credential-less build
    changes nothing."""
    if not (_oauth_token() or os.environ.get("ANTHROPIC_API_KEY")
            or os.environ.get("ANTHROPIC_AUTH_TOKEN")):
        raise LLMError("no LLM credentials: set CLAUDE_CODE_OAUTH_TOKEN "
                       "(claude CLI) or ANTHROPIC_API_KEY (Anthropic API)")


def _get_client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()  # ANTHROPIC_API_KEY from env
    return _client


def _tail(text, limit=500):
    text = (text or "").strip()
    return text if len(text) <= limit else "…" + text[-limit:]


def _complete_cli(prompt: str, *, model: str, timeout: float) -> str:
    """One headless `claude -p` call. The prompt goes in on stdin (no argv
    length limit); `--output-format json` prints a single result object."""
    cmd = [os.environ.get("RECALL_CLAUDE_BIN") or "claude",
           "-p", "--output-format", "json", "--model", model,
           "--tools", "", "--no-session-persistence"]
    # Claude Code ranks an API key, auth token or base URL above
    # CLAUDE_CODE_OAUTH_TOKEN; drop them so the call always uses the token.
    env = {k: v for k, v in os.environ.items() if k not in _CLI_DROP_ENV}
    try:
        proc = subprocess.run(cmd, input=prompt, capture_output=True,
                              encoding="utf-8", errors="replace",
                              timeout=timeout, env=env)
    except subprocess.TimeoutExpired as e:
        raise LLMError("claude CLI timed out after %ss" % timeout) from e
    except OSError as e:
        raise LLMError("claude CLI could not start: %s" % e) from e
    try:
        data = json.loads(proc.stdout)
    except ValueError:
        data = None
    # An API failure (e.g. 401) still prints a result object with is_error
    # and exits 1 — its `result` is the readable message.
    if isinstance(data, dict) and data.get("is_error"):
        raise LLMError("claude CLI reported an error (exit %d): %s"
                       % (proc.returncode, _tail(str(data.get("result")))))
    if proc.returncode != 0:
        raise LLMError("claude CLI exited %d: %s"
                       % (proc.returncode, _tail(proc.stderr or proc.stdout)))
    if not isinstance(data, dict):
        raise LLMError("claude CLI printed no JSON result object: %s"
                       % _tail(proc.stdout))
    result = data.get("result")
    text = result.strip() if isinstance(result, str) else ""
    if not text:
        raise LLMError("claude CLI returned no text (subtype=%s)"
                       % data.get("subtype"))
    return text


def complete(prompt: str, *, model: str, timeout: float = 180.0,
             max_tokens: int = 8192) -> str:
    """Single prompt → text completion. Raises LLMError on API failure or
    empty output (empty means the window would silently lose its summary).
    max_tokens applies to the SDK backend only (the CLI has no such flag)."""
    if before_call is not None:
        before_call()
    if _oauth_token():
        return _complete_cli(prompt, model=model, timeout=timeout)
    try:
        response = _get_client().with_options(timeout=timeout).messages.create(
            model=model,
            max_tokens=max_tokens,
            messages=[{"role": "user", "content": prompt}],
        )
    except anthropic.AnthropicError as e:
        # Catch the SDK root (APIError/connection/timeout/status + client-side
        # errors like a missing key), not just APIError. consolidate.synthesize
        # only catches LLMError; a raw AnthropicError escaping here would abort
        # run_consolidate before it saves the syntheses that already succeeded.
        raise LLMError("anthropic API call failed: %s" % e) from e
    text = "\n".join(
        block.text for block in response.content if block.type == "text"
    ).strip()
    if not text:
        raise LLMError("anthropic API returned no text (stop_reason=%s)"
                       % response.stop_reason)
    return text
