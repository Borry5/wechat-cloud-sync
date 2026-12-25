"""Fast regex + context-aware sensitive-info detection, auto-tagging, and redaction engine.

Pure Python stdlib, shared identically between `assistant/` and `server/`.
Designed for high-throughput batch scanning with single-pass prefilters and
separate local-storage vs cloud-sync switches.
"""

from __future__ import annotations

import copy
import re
from typing import Any, Sequence
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

DEFAULT_POLICY: dict[str, Any] = {
    "enabled": True,
    "level": "high_risk",  # none | credentials_only | high_risk | strict_with_pseudonyms
    "auto_tag": True,
    "context_detect": True,
    "local_storage_mode": "raw",   # raw | redact | drop
    "cloud_sync_mode": "redact",   # allow | redact | drop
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

RULE_TO_TAG: dict[str, str] = {
    "pem_key": "credential",
    "jwt": "credential",
    "api_key": "credential",
    "password": "credential",
    "crypto_seed": "credential",
    "otp": "otp",
    "id_card": "id_card",
    "bank_card": "bank_card",
    "phone": "phone",
    "email": "email",
    "address": "address",
    "url_query": "url_query",
    "ipv4": "ipv4",
    "context_secret": "context_secret",
    "custom": "custom",
}

TAG_LABELS: dict[str, str] = {
    "credential": "密钥/密码",
    "otp": "验证码",
    "id_card": "身份证",
    "bank_card": "银行卡",
    "phone": "手机号",
    "email": "邮箱",
    "address": "详细住址",
    "url_query": "链接敏感参数",
    "ipv4": "IP地址",
    "context_secret": "上下文疑似敏感",
    "custom": "自定义敏感词",
}

_VALID_LOCAL_MODES = frozenset({"raw", "redact", "drop"})
_VALID_CLOUD_MODES = frozenset({"allow", "redact", "drop"})

# Compiled regex patterns
_DIGIT_RE = re.compile(r"\d")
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
    r"AIza[0-9A-Za-z_-]{32,}|xox[baprs]-[0-9A-Za-z-]{16,}|wx_comm_[A-Za-z0-9_-]{16,})\b"
)
_PWD_ASSIGN_RE = re.compile(
    r"(?<![A-Za-z0-9_?&])((?:支付密码|取款密码|登录密码|开机密码|wifi密码|密码|口令|卡密|兑换码|password|passwd|pwd|私钥|密钥|token|secret|cvv|cvc|安全码)\s*(?:是|为|[:：=])\s*)(?!REDACTED\b|\[)([^\s，,。；;\"'<>）)&]{3,64})",
    re.I,
)
_OTP_RE = re.compile(r"((?:验证码|校验码|动态码|取件码?|otp)\s*(?:是|为|[:：=])?\s*)(\d{4,8})(?!\d)", re.I)
_ADDR_RE = re.compile(
    r"([\u4e00-\u9fa5A-Za-z0-9]{2,20}(?:省|市|区|县))?"
    r"([\u4e00-\u9fa5A-Za-z0-9]{1,18}(?:路|街|巷|大道|小区|花园|大厦|公寓|广场|苑|邨|弄|村))"
    r"\s*\d{1,4}\s*(?:号|栋|幢|座|单元|楼)"
    r"(?:\s*\d{1,4}\s*(?:号|单元|栋|室|房|户))?"
)
_CRYPTO_SEED_RE = re.compile(r"^(?:[a-z]{3,10}\s+){11}(?:[a-z]{3,10})(?:\s+[a-z]{3,10}){0,12}$")

# Fast substring prefilter sets
_SECRET_MARKERS = ("-----BEGIN", "eyJ", "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "AKIA", "AIza", "xox", "wx_comm_")
_ADDR_MARKERS = ("路", "街", "巷", "大道", "小区", "花园", "大厦", "公寓", "广场", "苑", "邨", "弄", "村")
_PWD_CUES_RE = re.compile(
    r"(?:支付密码|取款密码|登录密码|开机密码|wifi\s*密码|密码|口令|卡密|兑换码|password|passwd|pwd|私钥|密钥|token|cookie|api\s*key|secret|cvv|cvc|安全码|助记词)",
    re.I,
)
_OTP_CUES_RE = re.compile(r"(?:验证码|校验码|动态码|取件码|otp|验证吗)", re.I)
_ID_CUES_RE = re.compile(r"(?:身份证|证件号|护照号)", re.I)
_CARD_CUES_RE = re.compile(r"(?:银行卡|卡号|储蓄卡|信用卡|开户行|转账到)", re.I)
_SHORT_SECRET_FOLLOW_RE = re.compile(r"^[A-Za-z0-9!@#$%^&*_.+-]{4,32}$")
_SHORT_OTP_FOLLOW_RE = re.compile(r"^\d{4,8}$")
_SHORT_CARD_FOLLOW_RE = re.compile(r"^\d(?:[ -]?\d){11,18}$")
_SKIP_PLACEHOLDERS = frozenset({"[图片]", "[动画表情]", "[语音]", "[视频]", "[通话]", "[表情]", "[文件]"})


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
        "auto_tag",
        "context_detect",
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
    lm = str(raw.get("local_storage_mode") or "").strip().lower()
    if lm in _VALID_LOCAL_MODES:
        policy["local_storage_mode"] = lm
    cm = str(raw.get("cloud_sync_mode") or "").strip().lower()
    if cm in _VALID_CLOUD_MODES:
        policy["cloud_sync_mode"] = cm
    elif "enabled" in raw and isinstance(raw["enabled"], bool) and "cloud_sync_mode" not in raw:
        policy["cloud_sync_mode"] = "redact" if raw["enabled"] else "allow"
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


def _apply_rules(text: str, pol: dict[str, Any], *, redact: bool) -> tuple[str, dict[str, int]]:
    """Fast prefiltered single-pass rule matcher/redactor."""
    hits: dict[str, int] = {}
    out = text

    def _bump(rule: str, count: int) -> None:
        if count > 0:
            hits[rule] = hits.get(rule, 0) + count

    has_digit = bool(_DIGIT_RE.search(out))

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
        if any(mk in out for mk in _SECRET_MARKERS):
            if "-----BEGIN" in out:
                out, n = _PEM_RE.subn("[私钥已脱敏]", out) if redact else (out, len(_PEM_RE.findall(out)))
                _bump("pem_key", n)
            if "eyJ" in out:
                out, n = _JWT_RE.subn("[令牌已脱敏]", out) if redact else (out, len(_JWT_RE.findall(out)))
                _bump("jwt", n)
            out, n = _API_KEY_RE.subn("[密钥已脱敏]", out) if redact else (out, len(_API_KEY_RE.findall(out)))
            _bump("api_key", n)
        if _PWD_CUES_RE.search(out):
            out, n = (
                _PWD_ASSIGN_RE.subn(lambda m: f"{m.group(1)}[密码已脱敏]", out)
                if redact
                else (out, len(_PWD_ASSIGN_RE.findall(out)))
            )
            _bump("password", n)
        if has_digit and _OTP_CUES_RE.search(out):
            out, n = (
                _OTP_RE.subn(lambda m: f"{m.group(1)}[验证码]", out)
                if redact
                else (out, len(_OTP_RE.findall(out)))
            )
            _bump("otp", n)
        if " " in out and out.isascii() and out.islower() and 45 <= len(out) <= 260:
            if _CRYPTO_SEED_RE.match(out.strip()):
                _bump("crypto_seed", 1)
                if redact:
                    out = "[助记词已脱敏]"

    if has_digit and pol["redact_id_card"] and len(out) >= 18:
        out, n = _ID_CARD_RE.subn("[身份证号]", out) if redact else (out, len(_ID_CARD_RE.findall(out)))
        _bump("id_card", n)

    if has_digit and pol["redact_bank_card"] and len(out) >= 16:
        card_hits = 0

        def _card_sub(m: re.Match[str]) -> str:
            nonlocal card_hits
            digits = re.sub(r"[ -]", "", m.group(1))
            if _luhn_ok(digits):
                card_hits += 1
                return "[银行卡号]"
            return m.group(0)

        if redact:
            out = _BANK_CAND_RE.sub(_card_sub, out)
        else:
            for m in _BANK_CAND_RE.finditer(out):
                if _luhn_ok(re.sub(r"[ -]", "", m.group(1))):
                    card_hits += 1
        _bump("bank_card", card_hits)

    if has_digit and pol["redact_phone"] and len(out) >= 11:
        out, n = _PHONE_RE.subn("[手机号]", out) if redact else (out, len(_PHONE_RE.findall(out)))
        _bump("phone", n)

    if pol["redact_email"] and "@" in out:
        out, n = _EMAIL_RE.subn("[邮箱]", out) if redact else (out, len(_EMAIL_RE.findall(out)))
        _bump("email", n)

    if has_digit and pol["redact_address"] and any(mk in out for mk in _ADDR_MARKERS):
        out, n = _ADDR_RE.subn("[地址]", out) if redact else (out, len(_ADDR_RE.findall(out)))
        _bump("address", n)

    if has_digit and pol["redact_ipv4"] and "." in out:
        out, n = _IPV4_RE.subn("[IP]", out) if redact else (out, len(_IPV4_RE.findall(out)))
        _bump("ipv4", n)

    custom = pol.get("custom_terms") or []
    if custom:
        c_hits = 0
        for term in sorted(custom, key=len, reverse=True):
            if term in out:
                cnt = out.count(term)
                if redact:
                    out = out.replace(term, "[自定义脱敏]")
                c_hits += cnt
        _bump("custom", c_hits)

    return out, hits


def _detect_context_followup(text: str, prev_texts: Sequence[str] | None) -> list[str]:
    """Detect short reply messages whose sensitivity is only revealed by the previous 1-3 messages."""
    if not prev_texts:
        return []
    stripped = text.strip()
    if not stripped or len(stripped) > 48 or stripped in _SKIP_PLACEHOLDERS:
        return []
    ctx = " ".join(p for p in prev_texts if p and p not in _SKIP_PLACEHOLDERS)
    if not ctx:
        return []
    tags: list[str] = []
    if _SHORT_OTP_FOLLOW_RE.match(stripped) and _OTP_CUES_RE.search(ctx):
        tags.append("otp")
    elif _SHORT_CARD_FOLLOW_RE.match(stripped) and _CARD_CUES_RE.search(ctx):
        tags.append("bank_card")
    elif _SHORT_SECRET_FOLLOW_RE.match(stripped) and _PWD_CUES_RE.search(ctx):
        # Require at least one digit or special char to cut false positives on plain English words
        if _DIGIT_RE.search(stripped) or any(ch in stripped for ch in "!@#$%^&*_+-."):
            tags.append("context_secret")
    elif len(stripped) >= 12 and _ID_CUES_RE.search(ctx) and _ID_CARD_RE.search(stripped):
        tags.append("id_card")
    return tags


def redact_text(text: str, policy: dict[str, Any] | None = None) -> tuple[str, dict[str, int]]:
    """Apply configured redaction rules. Returns (redacted_text, hits_by_rule)."""
    if not text or text in _SKIP_PLACEHOLDERS:
        return text or "", {}
    pol = normalize_policy(policy)
    if not pol.get("enabled"):
        return text, {}
    return _apply_rules(text, pol, redact=True)


def detect_sensitive(
    text: str,
    prev_texts: Sequence[str] | None = None,
    policy: dict[str, Any] | None = None,
    *,
    apply_redact: bool = True,
) -> dict[str, Any]:
    """Fast regex + sliding-context detector returning tags, risk score, hits, and optionally redacted text."""
    if not text or text in _SKIP_PLACEHOLDERS:
        return {"tags": [], "hits": {}, "risk": "none", "text": text or ""}

    pol = normalize_policy(policy)
    # Build scanning policy so tagging works even when cloud redaction is turned off
    scan_pol = pol if pol.get("enabled") else normalize_policy({**pol, "level": "high_risk", "enabled": True})
    red_out, hits = _apply_rules(text, scan_pol, redact=(apply_redact and pol.get("enabled", False)))

    tags: set[str] = {RULE_TO_TAG.get(k, k) for k in hits}
    if pol.get("context_detect", True):
        ctx_tags = _detect_context_followup(text, prev_texts)
        for ct in ctx_tags:
            tags.add(ct)
            hits[ct] = hits.get(ct, 0) + 1
            if apply_redact and pol.get("enabled", False) and ct in ("otp", "context_secret"):
                red_out = "[上下文敏感信息已脱敏]"

    if not tags:
        risk = "none"
    elif tags & {"credential", "id_card", "bank_card", "otp", "context_secret"}:
        risk = "high"
    elif tags & {"phone", "address", "url_query", "custom"}:
        risk = "medium"
    else:
        risk = "low"

    return {
        "tags": sorted(tags),
        "hits": hits,
        "risk": risk,
        "text": red_out if (apply_redact and pol.get("enabled", False)) else text,
    }


def policy_summary(policy: dict[str, Any] | None) -> str:
    pol = normalize_policy(policy)
    if not pol["enabled"]:
        return f"none (不脱敏 | 本地={pol['local_storage_mode']} · 云端={pol['cloud_sync_mode']})"
    active = [k.replace("redact_", "") for k, v in pol.items() if k.startswith("redact_") and v]
    if pol.get("context_detect"):
        active.append("context")
    if pol.get("pseudonymize_contacts"):
        active.append("pseudonyms")
    if pol.get("custom_terms"):
        active.append(f"custom({len(pol['custom_terms'])})")
    return f"{pol['level']} [{', '.join(active)}] | 本地={pol['local_storage_mode']} · 云端={pol['cloud_sync_mode']}"
