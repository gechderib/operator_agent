"""Keys built from the *meaning* of an action.

Two attempts to do the same thing must produce the same key, so the database
refuses the second and the outside service recognises a repeat. A key is
therefore never random: it is made from who, what and which step.
"""

from __future__ import annotations

import hashlib
import re

from operator_agent.domain.enums import ActionType

_SEPARATOR = ":"
_UNSAFE = re.compile(r"[^a-z0-9._-]+")
MAX_KEY_LENGTH = 200


def _clean(part: object) -> str:
    text = _UNSAFE.sub("-", str(part).strip().lower()).strip("-")
    if not text:
        raise ValueError("a key part must not be empty")
    return text


def meaning_key(action: ActionType, *parts: object) -> str:
    """The key of one outward action, e.g. ``send_mail:<person>:followup:2``.

    ``parts`` name the subject and the step, most general first. The same
    arguments always give the same key.
    """
    if not parts:
        raise ValueError("a meaning key needs at least one part besides the action")
    key = _SEPARATOR.join([action.value, *(_clean(part) for part in parts)])
    if len(key) > MAX_KEY_LENGTH:
        digest = hashlib.sha256(key.encode()).hexdigest()[:32]
        key = f"{key[: MAX_KEY_LENGTH - 33]}{_SEPARATOR}{digest}"
    return key
