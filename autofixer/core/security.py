"""Secret and PII detection, redaction, and safe source validation across boundaries."""
from pathlib import Path
import re
from typing import Any

SECRET_KEY_NAME = (
    r"(?:[\w.-]{1,48}[_-])?(?:(?:access|refresh|auth|session|id|client|private|api|bot)[_-]?)?"
    r"(?:token|password|passwd|пароль|secret(?:[_-]?key)?|(?:api|private)[_-]?key|authorization|cookie)"
)
SECRET_FIELD_RE = re.compile(SECRET_KEY_NAME + r"$", re.I)

PRIVATE_KEY_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----")
PRIVATE_KEY_HEADER_RE = re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")
TOKEN_RE = re.compile(
    r"\b(?:bearer\s+[A-Za-z0-9._~+/=-]{8,}|basic\s+[A-Za-z0-9+/=]{16,}"
    r"|sk-[A-Za-z0-9_-]{12,}|gh[pousr]_[A-Za-z0-9]{16,}|glpat-[A-Za-z0-9_-]{16,}"
    r"|xox[baprs]-[A-Za-z0-9-]{12,}|AKIA[0-9A-Z]{16})\b"
    r"|\b\d{6,}:[A-Za-z0-9_-]{24,}\b",
    re.I,
)
ASSIGNED_SECRET_RE = re.compile(
    r"(\b" + SECRET_KEY_NAME + r"""["']?\s*[:=]\s*["'`]?)([^\s"',;}\]]+)""",
    re.I,
)
# For source-code scanning, match hardcoded quoted string literals on the same line
# (avoiding false positives on code expressions like `token = Path(...)` or `'Bearer ' + tok`).
SOURCE_LITERAL_SECRET_RE = re.compile(
    r"\b" + SECRET_KEY_NAME + r"""["']?[ \t]*[:=][ \t]*["'`](?!Bearer[ \t]*["'`]|Basic[ \t]*["'`]|\[REDACTED\])([^"'`\r\n]{6,})["'`]""",
    re.I,
)
URL_WITH_SECRET_RE = re.compile(r"https?://[^\s]*(?:@|\?[^\s]*(?:token|key|secret|auth|pass)[^\s]*)", re.I)
PHONE_RE = re.compile(r"(?<!\w)(?:\+?\d[\s().-]*){10,15}(?!\w)")
EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

FORBIDDEN_PATH_RE = re.compile(
    r"(?:^|/)(?:\.git|\.env(?:\..*)?|secrets?|credentials?|private[_-]?keys?|node_modules)(?:/|$)",
    re.I,
)

# Machine identifiers (SHA-256 digests, UUIDs, Telegram supergroup IDs -100...) that should not trigger phone false positives.
_MACHINE_ID_RE = re.compile(
    r"\b[a-f0-9]{40,64}\b|\b[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}\b|-100\d{9,13}\b",
    re.I,
)


_ISO_DATE_RE = re.compile(r"\b(?:19|20)\d{2}[-/.]\d{2}[-/.]\d{2}\b")
_IPV4_RE = re.compile(r"^(?:\d{1,3}\.){3}\d{1,3}$")


def _is_non_phone_number(raw: str, full_text: str, start: int) -> bool:
    stripped = raw.strip()
    if start > 0 and full_text[start - 1] == "-" and stripped.startswith("100") and stripped.isdigit() and len(stripped) >= 12:
        return True
    if stripped.isdigit() and len(stripped) == 10 and 1_000_000_000 <= int(stripped) <= 2_200_000_000:
        return True
    if _ISO_DATE_RE.search(stripped) or _IPV4_RE.fullmatch(stripped):
        return True
    if _MACHINE_ID_RE.fullmatch(stripped):
        return True
    return False


def _has_phone(text: str) -> bool:
    for match in PHONE_RE.finditer(text):
        if not _is_non_phone_number(match.group(0), text, match.start()):
            return True
    return False


def contains_secrets(value: Any) -> bool:
    """Return True only when raw credentials/keys/tokens are detected (excludes PII like phone/email)."""
    if isinstance(value, dict):
        return any(
            (isinstance(k, str) and bool(SECRET_FIELD_RE.fullmatch(k.strip())))
            or contains_secrets(k)
            or contains_secrets(v)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_secrets(item) for item in value)
    if isinstance(value, str):
        cleaned = _MACHINE_ID_RE.sub("", value)
        return bool(
            PRIVATE_KEY_HEADER_RE.search(cleaned)
            or TOKEN_RE.search(cleaned)
            or ASSIGNED_SECRET_RE.search(cleaned)
            or URL_WITH_SECRET_RE.search(cleaned)
        )
    return False


def contains_sensitive(value: Any) -> bool:
    if isinstance(value, dict):
        return any(
            (isinstance(k, str) and bool(SECRET_FIELD_RE.fullmatch(k.strip())))
            or contains_sensitive(k)
            or contains_sensitive(v)
            for k, v in value.items()
        )
    if isinstance(value, (list, tuple)):
        return any(contains_sensitive(item) for item in value)
    if isinstance(value, str):
        cleaned = _MACHINE_ID_RE.sub("", value)
        return bool(
            PRIVATE_KEY_HEADER_RE.search(cleaned)
            or TOKEN_RE.search(cleaned)
            or ASSIGNED_SECRET_RE.search(cleaned)
            or URL_WITH_SECRET_RE.search(cleaned)
            or _has_phone(cleaned)
            or EMAIL_RE.search(cleaned)
        )
    return type(value) is int and abs(value) >= 10**10


def redact_text(text: str) -> str:
    result = PRIVATE_KEY_RE.sub("[REDACTED_PRIVATE_KEY]", text)
    result = PRIVATE_KEY_HEADER_RE.sub("[REDACTED_PRIVATE_KEY]", result)
    result = TOKEN_RE.sub("[REDACTED_TOKEN]", result)
    result = ASSIGNED_SECRET_RE.sub(r"\1[REDACTED]", result)
    result = URL_WITH_SECRET_RE.sub("[REDACTED_URL]", result)
    result = EMAIL_RE.sub("[REDACTED_EMAIL]", result)

    def _redact_phone(match: re.Match[str]) -> str:
        raw = match.group(0)
        if _is_non_phone_number(raw, result, match.start()):
            return raw
        return "[REDACTED_PHONE]"

    return PHONE_RE.sub(_redact_phone, result)


def redact_value(value: Any) -> Any:
    if isinstance(value, dict):
        sanitized: dict[Any, Any] = {}
        for key, item in value.items():
            if isinstance(key, str) and SECRET_FIELD_RE.fullmatch(key.strip()):
                sanitized[key] = "[REDACTED]"
            else:
                sanitized[key] = redact_value(item)
        return sanitized
    if isinstance(value, list):
        return [redact_value(item) for item in value]
    if isinstance(value, tuple):
        return [redact_value(item) for item in value]
    if isinstance(value, str):
        return redact_text(value)
    return value


TEST_PATH_RE = re.compile(
    r"(?:^|/)(?:tests?|__tests__|spec)/|(?:^|/)test_[^/]+$|(?:[._-]test|Test)\.[A-Za-z0-9]+$"
)


def is_test_path(rel_path: str) -> bool:
    return bool(TEST_PATH_RE.search(rel_path.replace("\\", "/")))


def validate_source_text(
    text: str,
    *,
    strict_pii: bool = False,
    allow_test_literals: bool = False,
    context_path: str = "",
) -> None:
    where = f" in {context_path}" if context_path else ""
    if "\0" in text:
        raise ValueError(f"binary or null-byte content rejected{where}")
    if PRIVATE_KEY_HEADER_RE.search(text):
        raise ValueError(f"credential detected in source content{where}: private key header")
    if TOKEN_RE.search(text):
        raise ValueError(
            f"credential detected in source content{where}: real-shaped token/key prefix "
            "(avoid sk-*, ghp_*, glpat-*, AKIA*, Bearer/Basic <long-token> even in tests; use short dummy values)"
        )
    if not allow_test_literals and SOURCE_LITERAL_SECRET_RE.search(text):
        raise ValueError(f"credential detected in source content{where}: hardcoded secret literal assignment")
    if strict_pii and (PHONE_RE.search(_MACHINE_ID_RE.sub("", text)) or EMAIL_RE.search(text)):
        raise ValueError(f"sensitive PII detected in source content{where}")


def is_safe_relative_path(raw: str) -> bool:
    if not isinstance(raw, str) or not raw or "\0" in raw:
        return False
    path = Path(raw)
    if path.is_absolute() or ".." in path.parts or ".git" in path.parts:
        return False
    if raw.startswith(("/", "\\")) or "\\" in raw:
        return False
    return True


def is_forbidden_path(raw: str) -> bool:
    return not is_safe_relative_path(raw) or bool(FORBIDDEN_PATH_RE.search(raw))
