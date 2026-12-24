"""Granular high-risk content redaction engine (shared logic for assistant & server).

Pure Python stdlib, safe for batch and retroactive runs.
"""

from __future__ import annotations

import copy
import re
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    "level": "high_risk",  # none | credentials_only | high_risk | strict_with_pseudonyms
    "redact_phone": True,
    "redact_id_card": True,
    "redact_bank_card": True,
    "redact_email": True,
    "redact_secrets": True,
    "redact_url_queries": True,
    "redact_address": True,
    "redact_ipv4": False,
    "pseudonymize_contacts": False,
    "custom_terms": [],
}

LEVEL_PRESETS: dict[str, dict[str, bool]] = {
    "none": {
        "enabled": False,
        "redact_phone": False,
        "redact_id_card": False,
        "redact_bank_card": False,
        "redact_email": False,
        "redact_secrets": False,
        "redact_url_queries": False,
        "redact_address": False,
        "redact_ipv4": False,
        "pseudonymize_contacts": False,
    },
    "credentials_only": {
        "enabled": True,
        "redact_phone": False,
        "redact_id_card": True,
        "redact_bank_card": True,
        "redact_email": False,
        "redact_secrets": True,
        "redact_url_queries": True,
        "redact_address": False,
        "redact_ipv4": False,
        "pseudonymize_contacts": False,
    },
    "high_risk": {
        "enabled": True,
        "redact_phone": True,
        "redact_id_card": True,
        "redact_bank_card": True,
        "redact_email": True,
        "redact_secrets": True,
        "redact_url_queries": True,
        "redact_address": True,
        "redact_ipv4": False,
        "pseudonymize_contacts": False,
    },
    "strict_with_pseudonyms": {
        "enabled": True,
        "redact_phone": True,
        "redact_id_card": True,
        "redact_bank_card": True,
        "redact_email": True,
        "redact_secrets": True,
        "redact_url_queries": True,
        "redact_address": True,
        "redact_ipv4": True,
        "pseudonymize_contacts": True,
    },
}

_PHONE_RE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?(1[3-9]\d{9})(?!\d)")
_ID_CARD_RE = re.compile(
    r"(?<!\d)([1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[\dXx])(?!\d)"
)
_BANK_CAND_RE = re.compile(r"(?<!\d)(\d(?:[ -]?\d){15,18})(?!\d)")
_EMAIL_RE = re.compile(r"(?<![A-Za-z0-9._%+-])([A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,24})(?![A-Za-z0-9._%+-])")
_IPV4_RE = re.compile(
    r"(?<!\d)((?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d))(?!\d)"
)
_URL_RE = re.compile(r"https?://[^\s<>'\"）)】，。；;]+", re.I)

_SENSITIVE_QUERY_KEYS = frozenset({
    "key", "token", "access_token", "refresh_token", "api_key", "apikey",
    "secret", "sig", "sign", "signature", "auth", "authorization", "code",
    "pwd", "password", "pass", "passwd", "ticket", "sid", "session",
    "sessionid", "cookie", "x-amz-signature", "credential",
})

_PEM_RE = re.compile(
    r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----.*?-----END [A-Z0-9 ]*PRIVATE KEY-----",
    re.S,
)
_JWT_RE = re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")
_API_KEY_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_-]{16,}|gh[pousr]_[A-Za-z0-9]{20,}|AKIA[0-9A-Z]{16}|"
    r"AIza[0-9A-Za-z_-]{32,}|xox[baprs]-[0-9A-Za-z-]{16,})\b"
)
_PWD_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_?&])((?:密码|口令|password|passwd|pwd|私钥|密钥|token|secret)\s*(?:是|为|[:：=])\s*)(?!REDACTED\b|\[)([^\s，,。；;\"'<>）)&]{4,64})",
    re.I,
)
_OTP_RE = re.compile(r"((?:验证码|校验码|动态码|取件码?)\s*(?:是|为|[:：=])?\s*)(\d{4,8})(?!\d)")
_ADDR_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9]{2,20}(?:省|市|区|县))?"
    r"([\u4e00-\u9fa5A-Za-z0-9]{1,18}(?:路|街|巷|大道|小区|花园|大厦|公寓|广场|苑|邨|弄|村))"
    r"\s*\d{1,4}\s*(?:号|栋|幢|座|单元|楼)"
    r"(?:\s*\d{1,4}\s*(?:号|单元|栋|室|房|户))?"
)


def normalize_policy(raw: dict[str, Any] | None) -> dict[str, Any]:
    policy = copy.deepcopy(DEFAULT_POLICY)
    if not isinstance(raw, dict):
        return policy
    level = str(raw.get("level") or policy["level"]).strip()
    if level in LEVEL_PRESETS:
        policy["level"] = level
        policy.update(LEVEL_PRESETS[level])
    for key in (
        "enabled",
        "redact_phone",
        "redact_id_card",
        "redact_bank_card",
        "redact_email",
        "redact_secrets",
        "redact_url_queries",
        "redact_address",
        "redact_ipv4",
        "pseudonymize_contacts",
    ):
        if key in raw and isinstance(raw[key], bool):
            policy[key] = raw[key]
    terms = raw.get("custom_terms")
    if isinstance(terms, list):
        cleaned = []
        seen = set()
        for item in terms[:200]:
            s = str(item or "").strip()
            if s and len(s) <= 64 and s not in seen:
                seen.add(s)
                cleaned.append(s)
        policy["custom_terms"] = cleaned
    return policy


def _luhn_ok(digits: str) -> bool:
    if not digits.isdigit() or not (16 <= len(digits) <= 19):
        return False
    # Ignore uniform strings like 1111111111111111
    if len(set(digits)) == 1:
        return False
    total = 0
    for idx, ch in enumerate(reversed(digits)):
        d = int(ch)
        if idx % 2 == 1:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return total % 10 == 0


def _scrub_url(url: str) -> tuple[str, int]:
    try:
        parts = urlsplit(url)
    except ValueError:
        return url, 0
    if not parts.query:
        return url, 0
    pairs = parse_qsl(parts.query, keep_blank_values=True)
    changed = 0
    new_pairs = []
    for k, v in pairs:
        if k.lower() in _SENSITIVE_QUERY_KEYS and v:
            new_pairs.append((k, "REDACTED"))
            changed += 1
        else:
            new_pairs.append((k, v))
    if not changed:
        return url, 0
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(new_pairs), parts.fragment)), changed


def redact_text(text: str, policy: dict[str, Any] | None = None) -> tuple[str, dict[str, int]]:
    """Apply configured redaction rules. Returns (redacted_text, hits_by_rule)."""
    if not text:
        return "", {}
    pol = normalize_policy(policy)
    if not pol.get("enabled"):
        return text, {}

    hits: dict[str, int] = {}
    out = text

    def _bump(rule: str, count: int) -> None:
        if count > 0:
            hits[rule] = hits.get(rule, 0) + count

    if pol["redact_url_queries"] and "://" in out:
        url_hits = 0

        def _url_sub(m: re.Match[str]) -> str:
            nonlocal url_hits
            cleaned, cnt = _scrub_url(m.group(0))
            url_hits += cnt
            return cleaned

        out = _URL_RE.sub(_url_sub, out)
        _bump("url_query", url_hits)

    if pol["redact_secrets"]:
        out, n = _PEM_RE.subn("[私钥已脱敏]", out)
        _bump("pem_key", n)
        out, n = _JWT_RE.subn("[令牌已脱敏]", out)
        _bump("jwt", n)
        out, n = _API_KEY_RE.subn("[密钥已脱敏]", out)
        _bump("api_key", n)
        out, n = _PWD_ASSIGN_RE.subn(lambda m: f"{m.group(1)}[密码已脱敏]", out)
        _bump("password", n)
        out, n = _OTP_RE.subn(lambda m: f"{m.group(1)}[验证码]", out)
        _bump("otp", n)

    if pol["redact_id_card"]:
        out, n = _ID_CARD_RE.subn("[身份证号]", out)
        _bump("id_card", n)

    if pol["redact_bank_card"]:
        card_hits = 0

        def _card_sub(m: re.Match[str]) -> str:
            nonlocal card_hits
            digits = re.sub(r"[ -]", "", m.group(1))
            if _luhn_ok(digits):
                card_hits += 1
                return "[银行卡号]"
            return m.group(0)

        out = _BANK_CAND_RE.sub(_card_sub, out)
        _bump("bank_card", card_hits)

    if pol["redact_phone"]:
        out, n = _PHONE_RE.subn("[手机号]", out)
        _bump("phone", n)

    if pol["redact_email"]:
        out, n = _EMAIL_RE.subn("[邮箱]", out)
        _bump("email", n)

    if pol["redact_address"]:
        out, n = _ADDR_RE.subn("[地址]", out)
        _bump("address", n)

    if pol["redact_ipv4"]:
        out, n = _IPV4_RE.subn("[IP]", out)
        _bump("ipv4", n)

    custom = pol.get("custom_terms") or []
    if custom:
        c_hits = 0
        # Replace longest terms first to prevent partial overlaps
        for term in sorted(custom, key=len, reverse=True):
            if term in out:
                cnt = out.count(term)
                out = out.replace(term, "[自定义脱敏]")
                c_hits += cnt
        _bump("custom", c_hits)

    return out, hits


def policy_summary(policy: dict[str, Any] | None) -> str:
    pol = normalize_policy(policy)
    if not pol["enabled"]:
        return "none (不脱敏)"
    active = [k.replace("redact_", "") for k, v in pol.items() if k.startswith("redact_") and v]
    if pol.get("pseudonymize_contacts"):
        active.append("pseudonyms")
    if pol.get("custom_terms"):
        active.append(f"custom({len(pol['custom_terms'])})")
    return f"{pol['level']} [{', '.join(active)}]"
