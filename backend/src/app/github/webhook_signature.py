"""Proof that a webhook request really comes from GitHub.

GitHub and CodeSage share one secret. For every delivery GitHub computes

    HMAC-SHA256(key = secret, message = the request body, byte for byte)

and sends the result in the header ``X-Hub-Signature-256: sha256=<hex>``.
We compute the same value from the bytes we received. Only someone who
knows the secret can produce a matching value, and changing a single byte
of the body changes it.

This must run on the RAW body, before any parsing: parsing and re-encoding
JSON changes bytes (spacing, key order), and a parser should never see data
whose sender is not known yet.
"""

import hashlib
import hmac

SIGNATURE_HEADER = "X-Hub-Signature-256"
_PREFIX = "sha256="


def compute_signature(secret: bytes, raw_body: bytes) -> str:
    """The header value GitHub would send for this body."""
    return _PREFIX + hmac.new(secret, raw_body, hashlib.sha256).hexdigest()


def verify_signature(secret: bytes, raw_body: bytes, header: str | None) -> bool:
    """True only if ``header`` is the correct signature of ``raw_body``."""
    if not secret or header is None:
        return False
    expected = compute_signature(secret, raw_body)
    # compare_digest takes the same time wherever the first difference is.
    # A normal `==` stops at the first wrong character, and the time it
    # takes would tell an attacker how many leading characters were right.
    # Encoded to bytes because compare_digest refuses non-ASCII strings.
    return hmac.compare_digest(
        expected.encode("ascii"), header.encode("utf-8", "replace")
    )
