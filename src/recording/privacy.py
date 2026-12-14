"""Conservative filtering for browser-derived recording data."""

from __future__ import annotations

import re
from urllib.parse import unquote, urlsplit


_EMAIL = re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I)
_BEARER = re.compile(r"\bBearer\s+\S+", re.I)
_JWT = re.compile(r"\beyJ[A-Za-z0-9_-]{12,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b")
_OPAQUE = re.compile(r"(?<![A-Za-z0-9])[A-Za-z0-9_-]{40,}(?![A-Za-z0-9])")
_SENSITIVE_LABEL = re.compile(
    r"\b(password|passcode|security code|verification code|one.?time code|token|secret)\b",
    re.I,
)
_URL_QUERY_OR_FRAGMENT = re.compile(r"https?://[^\s]+[?#][^\s]*", re.I)


def safe_text(value: object, limit: int = 100) -> str | None:
    """Return short display text only when it does not resemble a secret."""
    if not isinstance(value, str):
        return None
    text = " ".join(value.split())
    if not text or len(text) > limit or _SENSITIVE_LABEL.search(text):
        return None
    if _URL_QUERY_OR_FRAGMENT.search(text):
        return None
    if _EMAIL.search(text) or _BEARER.search(text) or _JWT.search(text) or _OPAQUE.search(text):
        return None
    if re.search(r"(?<!\d)\d{6,}(?!\d)", text):
        return None
    return text


def safe_identifier(value: object, limit: int = 64) -> str | None:
    """Keep short CSS identifiers; reject values that can contain user data."""
    if not isinstance(value, str) or len(value) > limit:
        return None
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_-]*", value):
        return None
    if _SENSITIVE_LABEL.search(value) or _OPAQUE.search(value) or re.search(r"\d{6,}", value):
        return None
    return value


def safe_url(value: object) -> str | None:
    """Keep an HTTPS/HTTP origin and a conservative, query-free path."""
    if not isinstance(value, str):
        return None
    try:
        parsed = urlsplit(value)
        if parsed.scheme not in {"https", "http"} or not parsed.hostname:
            return None
        if parsed.username or parsed.password:
            return None
        host = parsed.hostname.encode("idna").decode("ascii").lower()
        if ":" in host and not host.startswith("["):
            host = f"[{host}]"
        if parsed.port:
            host = f"{host}:{parsed.port}"
        segments = []
        for segment in parsed.path.split("/"):
            if not segment:
                segments.append("")
            else:
                decoded = unquote(segment)
                if (
                    _EMAIL.search(decoded)
                    or _OPAQUE.fullmatch(decoded)
                    or re.search(r"\d{6,}", decoded)
                    or _SENSITIVE_LABEL.search(decoded)
                ):
                    segments.append("[redacted]")
                else:
                    segments.append(segment[:80])
        path = "/".join(segments) or "/"
        return f"{parsed.scheme}://{host}{path}"
    except (UnicodeError, ValueError):
        return None


def safe_flow_name(value: str) -> tuple[str, str]:
    """Return a display name and filesystem-safe slug."""
    display = " ".join(value.split())
    if not display or len(display) > 80 or any(ord(char) < 32 for char in display):
        raise ValueError("Flow name must contain 1 to 80 printable characters.")
    if "?" in display or "#" in display or safe_text(display, 80) is None:
        raise ValueError("Flow name contains sensitive or URL-like text.")
    slug = re.sub(r"[^a-z0-9]+", "-", display.lower()).strip("-")[:48].strip("-")
    if not slug:
        raise ValueError("Flow name must contain at least one letter or number.")
    return display, slug
