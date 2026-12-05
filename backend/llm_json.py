"""Pull a JSON object out of a model's reply, fences and prose around it included.

Restated from Kiro Crew's ``llm_helpers.parse_llm_json``, which an installed app
cannot import: a pure parser with no host policy in it. A model asked for "only the
JSON object" still wraps it in a Markdown fence or a sentence now and then, so a
strict parse that fails falls back to the first top-level JSON value of the wanted
type in the text.
"""

from __future__ import annotations

import json
import logging
from typing import Any

logger = logging.getLogger("kirocrew.app.issue-radar")

__all__ = ["parse_llm_json"]

_DECODER = json.JSONDecoder()


def _first_of_type(text: str, expected: type) -> Any | None:
    """The first top-level JSON value of *expected* embedded in *text*, or ``None``.

    Decodes at each ``{`` and ``[`` in order, so a stray brace in a preamble does not
    stop the scan, and a value of the wrong type is skipped whole (its inner values are
    not top-level). Deep nesting that overflows the decoder fails the whole scan.
    """
    i, n = 0, len(text)
    while i < n:
        if text[i] not in "{[":
            i += 1
            continue
        try:
            data, end = _DECODER.raw_decode(text, i)
        except RecursionError:
            return None
        except json.JSONDecodeError:
            i += 1
            continue
        if isinstance(data, expected):
            return data
        i = end
    return None


def parse_llm_json(text: str) -> dict | None:
    """The JSON object in a model's reply, or ``None`` when it holds none."""
    text = (text or "").strip()
    if not text:
        return None
    if text.startswith("```"):
        text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        found = _first_of_type(text, dict)
        if found is None:
            # The reply can quote an issue or a secret, so only its size is logged.
            logger.debug("issue-radar: no JSON object in a %d-character model reply", len(text))
        return found
    except RecursionError:
        return None
    return data if isinstance(data, dict) else None
