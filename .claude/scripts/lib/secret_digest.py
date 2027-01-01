"""The digest rule of the secret scan: is a 64-hex match a checksum rather than a credential?

A bare 64-hex string could be a key, so the scan flags it. A checksum whose own line proves it is one
(an image digest after `sha256:` or a `sha256sum` output line) is not a secret. The rule fails closed:
anything not proven a digest stays flagged, and a line that names a key, token, secret, password or
credential is never a digest.
"""

from __future__ import annotations

import re

SECRET_WORDS = ("key", "token", "secret", "password", "credential")
SHA256_PREFIX = "sha256:"
# `sha256sum` output: the hex at the start of the line, two spaces, then a file name.
SUM_LINE_RE = re.compile(r"[0-9a-fA-F]{64}  \*?[\w./-]+")
WORD_CHAR_RE = re.compile(r"\w")


def is_digest_context(line: str, start: int, end: int) -> bool:
    """True only when the 64-hex match at line[start:end] is proven a digest by its own line."""
    lowered = line.lower()
    if any(word in lowered for word in SECRET_WORDS):
        return False
    if start >= len(SHA256_PREFIX) and lowered[:start].endswith(SHA256_PREFIX):
        before = start - len(SHA256_PREFIX) - 1
        return before < 0 or not WORD_CHAR_RE.match(line[before])
    if start == 0:
        return SUM_LINE_RE.fullmatch(line.rstrip("\r\n")) is not None
    return False
