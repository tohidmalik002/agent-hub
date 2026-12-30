"""Secret scanner: run on everything before it is written to a shared file or pushed.

Aims for high recall on real key formats and few false positives on prose and code. Findings carry a
masked excerpt only; the full secret never leaves this module.
"""
from __future__ import annotations

import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Finding:
    kind: str
    line: int  # 1-based
    excerpt: str  # masked, never the full secret


class SecretFound(ValueError):
    """Raised when text meant for a shared file contains something that looks like a secret."""

    def __init__(self, findings: list[Finding]):
        self.findings = list(findings)
        shown = "; ".join(f"line {f.line}: {f.kind} {f.excerpt}" for f in self.findings[:5])
        more = f" (+{len(self.findings) - 5} more)" if len(self.findings) > 5 else ""
        super().__init__(f"possible secret(s) found: {shown}{more}")


# Token formats with a distinctive prefix. Order matters: specific before generic (overlaps keep the first).
_TOKEN_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-|svcacct-|admin-)?[A-Za-z0-9_-]{20,}")),
    ("stripe_key", re.compile(r"\b(?:sk|rk|pk)_live_[A-Za-z0-9]{16,}")),
    ("github_token", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{30,}")),
    ("github_token", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{30,}")),
    ("gitlab_token", re.compile(r"\bglpat-[A-Za-z0-9_-]{20,}")),
    ("huggingface_token", re.compile(r"\bhf_[A-Za-z0-9]{20,}")),
    ("groq_key", re.compile(r"\bgsk_[A-Za-z0-9]{20,}")),
    ("npm_token", re.compile(r"\bnpm_[A-Za-z0-9]{20,}")),
    ("sendgrid_key", re.compile(r"\bSG\.[A-Za-z0-9_-]{22}\.[A-Za-z0-9_-]{43}")),
    ("google_oauth_token", re.compile(r"\bya29\.[A-Za-z0-9._-]{20,}")),
    ("aws_access_key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abposr]-[A-Za-z0-9-]{10,}")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{35}")),
    ("nvidia_key", re.compile(r"\bnvapi-[A-Za-z0-9_-]{20,}")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{10,}")),
]
# These prefixes are followed by random characters; a "token" without any digit is a hyphenated word
# (e.g. "sk-learn-style-naming-convention"), not a key.
_NEEDS_DIGIT = {"openai_key", "anthropic_key", "nvidia_key", "slack_token"}

# Values captured in group 1 (the secret part of a longer match).
_GROUP_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("bearer_token", re.compile(r"\bBearer\s+([A-Za-z0-9._~+/-]{20,}=*)")),
    ("url_credentials", re.compile(r"\b[a-z][a-z0-9+.-]*://[^\s:/@]+:([^\s:/@]{3,})@", re.I)),
]

_PRIVATE_KEY = re.compile(r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY(?: BLOCK)?-----")

# name = value / name: value, where the name ends in a secret-ish word (optionally followed by a
# secret-ish suffix like _key). The name may be quoted (JSON/YAML); the value may be quoted with
# spaces/symbols inside. `\b` after the keyword rejects names like max_tokens, token_count, secret_name.
_ASSIGNMENT = re.compile(
    r"""(?ix)
    (?P<name>\b[A-Za-z0-9_.-]*?
        (?:password|passwd|pwd|secret|token|(?:api|access|auth|private|signing)[_-]?key)
        (?:_(?:key|token|secret|password|passwd|pwd))?
    )\b
    ['"]?\s*
    (?<![=!<>])(?::|=)(?!=)\s*            # one ':' or '=', not '==', '!=', '<=', '>='
    (?P<q>['"]?)
    (?P<value>
        (?<=")[^"\n]{6,}(?=")             # double-quoted: any chars but " and newline
      | (?<=')[^'\n]{6,}(?=')             # single-quoted: any chars but ' and newline
      | [^\s'"]{6,}                       # unquoted
    )
    (?P=q)
    """
)
_PLACEHOLDER_VALUES = frozenset({
    "none", "null", "true", "false", "undefined", "required", "optional", "password",
    "changeme", "change_me", "xxx", "...", "…", "***",
})
_PLACEHOLDER_TOKENS = frozenset({"your", "example", "placeholder", "redacted", "dummy", "sample", "changeme"})
_TEMPLATE_VALUE = re.compile(r"^(?:\$\{[^}]*\}|\{\{[^}]*\}\}|%\([^)]*\)s?)$")
_ALL_X = re.compile(r"^x{3,}$", re.I)
_BARE_VALUE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]*$")
_EXPLICIT_PASSWORD_NAME = re.compile(r"password|passwd|pwd", re.I)
_CODE_CHARS = set("()[]{}$%<>`\\,;")


def _mask(secret: str) -> str:
    keep = max(2, min(6, len(secret) // 4))
    return f"{secret[:keep]}…[{len(secret)} chars]"


def _has_digit_and_letter(s: str) -> bool:
    return any(c.isdigit() for c in s) and any(c.isalpha() for c in s)


def _looks_like_value(value: str, quoted: bool) -> bool:
    """True if an assigned value looks like a literal secret, not code, a placeholder or a word."""
    low = value.lower()
    if not quoted and any(c in _CODE_CHARS for c in value):
        return False
    if value.isdigit():
        return False
    if low in _PLACEHOLDER_VALUES or _ALL_X.fullmatch(low) or _TEMPLATE_VALUE.match(value):
        return False
    if value.startswith("<") and value.endswith(">"):
        return False
    tokens = [t for t in re.split(r"[^a-z0-9]+", low) if t]
    if any(t in _PLACEHOLDER_TOKENS or _ALL_X.fullmatch(t) for t in tokens):
        return False
    if not quoted and _BARE_VALUE.match(value) and not any(c.isdigit() for c in value):
        # Unquoted bare identifier/attribute path without digits: a variable or prose word.
        return False
    return True


def scan_secrets(text: str) -> list[Finding]:
    """Return findings (kind, 1-based line, masked excerpt) for anything in `text` that looks like a secret."""
    findings: list[tuple[int, Finding]] = []
    taken: list[tuple[int, int]] = []

    def line_of(pos: int) -> int:
        return text.count("\n", 0, pos) + 1

    def add(start: int, end: int, finding: Finding) -> None:
        if any(start < e and s < end for s, e in taken):
            return
        taken.append((start, end))
        findings.append((start, finding))

    for kind, pat in _TOKEN_PATTERNS:
        for m in pat.finditer(text):
            tok = m.group(0)
            if kind in _NEEDS_DIGIT and not _has_digit_and_letter(tok.split("-", 1)[-1]):
                continue
            add(m.start(), m.end(), Finding(kind, line_of(m.start()), _mask(tok)))

    for kind, pat in _GROUP_PATTERNS:
        for m in pat.finditer(text):
            value = m.group(1)
            if kind == "bearer_token" and not _has_digit_and_letter(value):
                continue
            if kind == "url_credentials" and not _looks_like_value(value, quoted=True):
                continue
            add(m.start(1), m.end(1), Finding(kind, line_of(m.start()), _mask(value)))

    for m in _PRIVATE_KEY.finditer(text):
        add(m.start(), m.end(), Finding("private_key", line_of(m.start()), m.group(0)))

    for m in _ASSIGNMENT.finditer(text):
        value = m.group("value")
        name = m.group("name")
        quoted = bool(m.group("q"))
        short_ok = quoted and bool(_EXPLICIT_PASSWORD_NAME.search(name))
        if len(value) < (6 if short_ok else 8):
            continue
        if not _looks_like_value(value, quoted=quoted):
            continue
        add(m.start("value"), m.end("value"),
            Finding("assignment", line_of(m.start()), f"{name}={_mask(value)}"))

    findings.sort(key=lambda t: t[0])
    return [f for _, f in findings]
