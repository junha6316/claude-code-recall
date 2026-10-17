# -*- coding: utf-8 -*-
"""Optional relevance filter for the MCP recall_search tool (TypeSafe's Jev).

The request is the one scripts/recall-gate.py jev_scores sends — keep the two
in sync. Opt-in via CCRECALL_TYPESAFE_API_KEY, because it sends search hits
off the server; with the key unset recall_search output is unchanged.
"""
from __future__ import annotations

import os
import json
import urllib.error
import urllib.request

from . import search

KEY_ENV = "CCRECALL_TYPESAFE_API_KEY"
URL = "https://api.typesafe.ai/v1/systemone"
# The gate gets 4s inside its 25s hook; an MCP call can wait longer, but a
# recall answer should not stall on its filter.
TIMEOUT = 10
# Low on purpose: Jev is less accurate on non-English/CJK text, and missing a
# relevant block costs more than keeping an extra one.
KEEP = 0.3
QUESTION = "Does `passage` contain information needed to answer `user_question`?"
CRITERIA = {
    "true": "The passage describes the work, decision, date, error or result the user is asking about",
    "false": "The passage is about a different topic and only shares a keyword",
}


def enabled() -> bool:
    return bool(os.environ.get(KEY_ENV))


def jev_scores(prompt, passages):
    """Ask Jev, in one request, whether each passage helps answer the prompt.

    Returns (scores, None) on success and (None, reason) on any failure. With
    the key unset it returns (None, None) without touching the network."""
    key = os.environ.get(KEY_ENV)
    if not key:
        return None, None
    body = {
        "model": "jev-latest",
        "state": {"user_question": prompt[:2000]},
        "questions": {
            "b%d" % n: {"type": "noul",
                        "instructions": {"passage": p, "question": QUESTION},
                        "criteria": CRITERIA}
            for n, p in enumerate(passages)
        },
    }
    try:
        req = urllib.request.Request(
            URL, data=json.dumps(body, ensure_ascii=False).encode("utf-8"), method="POST",
            headers={"Authorization": "Bearer " + key, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
            answers = json.loads(resp.read().decode("utf-8"))["answers"]
        return [float(answers["b%d" % n]["noul"]) for n in range(len(passages))], None
    except urllib.error.HTTPError as e:
        e.close()
        return None, "HTTP %d" % e.code
    except (KeyError, TypeError, ValueError):  # bad JSON, missing answers/noul
        return None, "unexpected response"
    except Exception as e:  # timeout, connection refused, DNS, ...
        reason = getattr(e, "reason", None) or e
        return None, (str(reason) or type(e).__name__)[:120]


def render_relevant(query, terms, thread_hits, timeline_hits) -> str:
    """recall_search output keeping only the hits Jev scores >= KEEP, highest
    first in each section. One line when none is kept; the plain ranked
    output when Jev fails. Blocking (one HTTPS call)."""
    passages = (["\n".join(search.thread_block(c, terms)) for c in thread_hits]
                + ["\n".join(search.timeline_block(h, terms)) for h in timeline_hits])
    scores, err = jev_scores(query, passages)
    if scores is None:
        if err:
            print("[jev] relevance check failed (%s); returned rank order" % err)
        return search.render_results(terms, thread_hits, timeline_hits)
    if not any(s >= KEEP for s in scores):
        return ("No past work relevant to this query (Jev judged none of %d hits "
                "relevant). Try other keywords, or recall_raw for raw conversations."
                % len(passages))
    thread_scored = list(zip(thread_hits, scores[:len(thread_hits)]))
    timeline_scored = list(zip(timeline_hits, scores[len(thread_hits):]))

    def by_score(scored):   # stable: equal scores keep rank order
        return [h for h, s in sorted(scored, key=lambda p: -p[1]) if s >= KEEP]

    # The ambiguity note compares keyword weights, so judge it on the kept
    # threads in rank order, not in Jev order.
    tied = search.ambiguous_candidates([c for c, s in thread_scored if s >= KEEP])
    return search.render_results(terms, by_score(thread_scored), by_score(timeline_scored),
                                 tied=tied)
