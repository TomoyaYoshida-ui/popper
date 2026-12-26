"""Cryptographic verbatim span grounding for literature claims and citation edges."""
from __future__ import annotations

import hashlib

from ..quote_binding import normalize_passage
from .schema import SpanVerificationResult

MIN_GROUNDED_QUOTE_CHARS = 12


def normalize_text(text: str) -> str:
    """Normalize CRLF/whitespace deterministically (aligned with popper.quote_binding)."""
    return normalize_passage(text.replace("\r\n", "\n").replace("\r", "\n"))


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def verify_span_grounding(
    fulltext: str | None,
    quote: str | None,
    *,
    expected_sha256: str | None = None,
    char_start: int | None = None,
    char_end: int | None = None,
    access_tier: str = "fulltext",
    min_quote_chars: int = MIN_GROUNDED_QUOTE_CHARS,
) -> SpanVerificationResult:
    """Verify that `quote` appears verbatim in normalized `fulltext` with matching SHA-256 & offsets.

    Rejects fabricated quotes, SHA-256 mismatches, out-of-bounds/mismatched offsets,
    missing fulltext, and `abstract_only` papers attempting to claim fulltext grounding.
    """
    norm_quote = normalize_text(quote) if isinstance(quote, str) else ""
    computed_sha = sha256_text(norm_quote) if norm_quote else ""

    if access_tier != "fulltext":
        return SpanVerificationResult(
            grounded=False,
            normalized_quote=norm_quote,
            char_start=None,
            char_end=None,
            span_sha256=computed_sha,
            rejection_reason="abstract_only_cannot_ground_fulltext",
        )

    if not isinstance(fulltext, str) or not fulltext.strip():
        return SpanVerificationResult(
            grounded=False,
            normalized_quote=norm_quote,
            char_start=None,
            char_end=None,
            span_sha256=computed_sha,
            rejection_reason="missing_fulltext",
        )

    if not norm_quote or len(norm_quote) < min_quote_chars:
        return SpanVerificationResult(
            grounded=False,
            normalized_quote=norm_quote,
            char_start=None,
            char_end=None,
            span_sha256=computed_sha,
            rejection_reason="empty_or_short_quote",
        )

    if expected_sha256 is not None:
        if not isinstance(expected_sha256, str) or expected_sha256.strip().lower() != computed_sha:
            return SpanVerificationResult(
                grounded=False,
                normalized_quote=norm_quote,
                char_start=None,
                char_end=None,
                span_sha256=computed_sha,
                rejection_reason="span_sha256_mismatch",
            )

    norm_fulltext = normalize_text(fulltext)

    if char_start is not None or char_end is not None:
        if (
            type(char_start) is not int
            or type(char_end) is not int
            or char_start < 0
            or char_end <= char_start
            or char_end > len(norm_fulltext)
        ):
            return SpanVerificationResult(
                grounded=False,
                normalized_quote=norm_quote,
                char_start=None,
                char_end=None,
                span_sha256=computed_sha,
                rejection_reason="offset_out_of_bounds",
            )
        if norm_fulltext[char_start:char_end] != norm_quote:
            return SpanVerificationResult(
                grounded=False,
                normalized_quote=norm_quote,
                char_start=None,
                char_end=None,
                span_sha256=computed_sha,
                rejection_reason="offset_text_mismatch",
            )
        return SpanVerificationResult(
            grounded=True,
            normalized_quote=norm_quote,
            char_start=char_start,
            char_end=char_end,
            span_sha256=computed_sha,
            rejection_reason=None,
        )

    idx = norm_fulltext.find(norm_quote)
    if idx < 0:
        return SpanVerificationResult(
            grounded=False,
            normalized_quote=norm_quote,
            char_start=None,
            char_end=None,
            span_sha256=computed_sha,
            rejection_reason="quote_not_found_in_fulltext",
        )

    return SpanVerificationResult(
        grounded=True,
        normalized_quote=norm_quote,
        char_start=idx,
        char_end=idx + len(norm_quote),
        span_sha256=computed_sha,
        rejection_reason=None,
    )


__all__ = [
    "MIN_GROUNDED_QUOTE_CHARS",
    "normalize_text",
    "sha256_text",
    "verify_span_grounding",
]
