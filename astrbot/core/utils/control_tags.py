"""Remove leading leftover control markers without rewriting literal body text.

Only the leading control prefix is interpreted. Code, XML and tag examples in
body text remain literal; plugins own the actual quote/mention/refusal actions.
"""

from __future__ import annotations

import re

from astrbot.core.message.components import Plain

CONTROL_TAG_RE = re.compile(
    r"(?:<(?:quote|mention|at)\s+id\s*=\s*(?:\"[^\"<>\r\n]+\"|'[^'<>\r\n]+')\s*/>|<refuse\s*/>)",
    re.IGNORECASE,
)
"""Known self-closing markers, matched only at the message prefix."""


def strip_control_tags(chain: list) -> int:
    """Edit leading Plain components in place; return changed-component count.

    Stop at body text or a non-Plain component. Whitespace after the last marker
    belongs to the body and is preserved. Split markers are not reassembled.
    """
    changed = 0
    # Track the logical line across Plain boundaries, including whitespace-only parts.
    at_line_start = True
    indent = ""
    for comp in chain:
        if not isinstance(comp, Plain):
            break
        text = comp.text
        if not text:
            continue
        end = 0
        while True:
            start = end
            while start < len(text) and text[start].isspace():
                char = text[start]
                if char in "\r\n":
                    at_line_start = True
                    indent = ""
                elif at_line_start:
                    indent += char
                start += 1
            if at_line_start and ("\t" in indent or len(indent) >= 4):
                break  # Indented code stays literal across component splits.
            match = CONTROL_TAG_RE.match(text, start)
            if match is None:
                break
            end = match.end()
            at_line_start = False
            indent = ""
        if end:
            comp.text = text[end:]
            changed += 1
        if comp.text.strip():
            break
    return changed
