"""Sensitive-data guard applied to every event before it reaches SQLite.

Two levels of protection:

* **Whole-event redaction** - the event came from a password control, a
  password manager, or a sensitive (banking / payments / auth) domain. Every
  free-text field is replaced with ``[REDACTED_SENSITIVE]``; for URLs only the
  scheme and host are kept so the analysis still sees "a banking site".
* **Inline redaction** - in every other event, substrings that look like
  credit-card numbers, SSNs / resident numbers, API keys, tokens, JWTs,
  private keys or ``password=...`` pairs are replaced in place.
"""
from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode

REDACTED = "[REDACTED_SENSITIVE]"

TEXT_FIELDS = ("window_title", "url", "element_name", "text", "detail")

PASSWORD_MANAGERS = (
    "1password", "bitwarden", "keepass", "keepassxc", "lastpass",
    "dashlane", "nordpass", "roboform", "enpass", "proton pass",
)

SENSITIVE_DOMAINS = (
    # payments / fintech
    "paypal.com", "venmo.com", "wise.com", "revolut.com", "stripe.com",
    "squareup.com", "cash.app", "payoneer.com", "toss.im", "kakaopay.com",
    "naverpay.com",
    # banks
    "chase.com", "bankofamerica.com", "wellsfargo.com", "citi.com",
    "capitalone.com", "americanexpress.com", "discover.com", "usbank.com",
    "schwab.com", "fidelity.com", "vanguard.com", "hsbc.com", "barclays.co.uk",
    "kbstar.com", "shinhan.com", "wooribank.com", "hanabank.com", "ibk.co.kr",
    "nonghyup.com", "kakaobank.com", "standardchartered.co.kr",
    # crypto
    "coinbase.com", "binance.com", "kraken.com", "upbit.com", "bithumb.com",
    # identity / auth
    "accounts.google.com", "login.microsoftonline.com", "login.live.com",
    "account.microsoft.com", "appleid.apple.com", "okta.com", "auth0.com",
    "onelogin.com", "duosecurity.com", "1password.com", "bitwarden.com",
    "lastpass.com", "irs.gov", "ssa.gov", "hometax.go.kr", "gov.kr",
)

SENSITIVE_HOST_KEYWORDS = ("bank", "banking", "creditunion", "brokerage")
SENSITIVE_PATH_KEYWORDS = (
    "/login", "/signin", "/sign-in", "/password", "/reset-password",
    "/2fa", "/mfa", "/oauth", "/checkout/payment", "/billing/payment",
)

SENSITIVE_QUERY_KEYS = re.compile(
    r"(token|key|secret|password|passwd|pwd|auth|session|sig|signature|code)",
    re.I,
)

_PATTERNS: list[re.Pattern] = [
    # PEM private keys
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    # JWT / JWS (header.payload[.signature])
    re.compile(r"\beyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)?"),
    # Provider keys
    re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_-]{20,}\b"),        # OpenAI / Anthropic
    re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),                       # Google
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b"),     # GitHub
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                    # AWS
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),                 # Slack
    re.compile(r"\b(?:sk|rk|pk)_(?:live|test)_[A-Za-z0-9]{16,}\b"),  # Stripe
    re.compile(r"\bBearer\s+[A-Za-z0-9._~+/=-]{16,}", re.I),
    # key=value secrets
    re.compile(
        r"(?i)\b(api[_-]?key|access[_-]?token|secret|client[_-]?secret|password|passwd|pwd|token)"
        r"(\s*[:=]\s*)(['\"]?)[^\s'\"]{4,}\3"
    ),
    # US SSN, Korean resident registration number
    re.compile(r"\b\d{3}-\d{2}-\d{4}\b"),
    re.compile(r"\b\d{6}-[1-4]\d{6}\b"),
]

_CARD_CANDIDATE = re.compile(r"\b(?:\d[ -]?){12,18}\d\b")


def _luhn_ok(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            if d > 9:
                d -= 9
        total += d
        alt = not alt
    return total % 10 == 0


def redact_text(text: str | None) -> tuple[str | None, bool]:
    """Redact sensitive substrings. Returns (new_text, changed)."""
    if not text:
        return text, False
    out = text
    for pat in _PATTERNS:
        if pat.groups >= 2 and "api" in pat.pattern:
            out = pat.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", out)
        else:
            out = pat.sub(REDACTED, out)

    def _card(m: re.Match) -> str:
        digits = re.sub(r"\D", "", m.group(0))
        if 13 <= len(digits) <= 19 and _luhn_ok(digits):
            return REDACTED
        return m.group(0)

    out = _CARD_CANDIDATE.sub(_card, out)
    return out, out != text


def _host(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def is_sensitive_url(url: str | None) -> bool:
    if not url:
        return False
    host = _host(url)
    if not host:
        return False
    for dom in SENSITIVE_DOMAINS:
        if host == dom or host.endswith("." + dom):
            return True
    labels = host.split(".")
    if any(k in label for label in labels[:-1] for k in SENSITIVE_HOST_KEYWORDS):
        return True
    try:
        path = urlsplit(url).path.lower()
    except ValueError:
        path = ""
    return any(path.startswith(p) or f"{p}/" in path or path.endswith(p) for p in SENSITIVE_PATH_KEYWORDS)


def strip_url(url: str) -> str:
    """Keep only scheme://host/ for a sensitive URL."""
    try:
        p = urlsplit(url)
        return urlunsplit((p.scheme, p.netloc.split("@")[-1], "/", "", "")) + REDACTED
    except ValueError:
        return REDACTED


def scrub_url_query(url: str | None) -> str | None:
    """Redact values of secret-looking query / fragment parameters.

    Returns the URL unchanged when nothing secret is present.
    """
    if not url:
        return url
    try:
        p = urlsplit(url)
    except ValueError:
        return url

    def scrub(qs: str) -> tuple[str, bool]:
        if "=" not in qs:
            return qs, False
        pairs = parse_qsl(qs, keep_blank_values=True)
        if not any(SENSITIVE_QUERY_KEYS.search(k) for k, _ in pairs):
            return qs, False
        clean = [(k, REDACTED if SENSITIVE_QUERY_KEYS.search(k) else v) for k, v in pairs]
        return urlencode(clean, safe="[]_"), True

    query, q_changed = scrub(p.query)
    frag, f_changed = scrub(p.fragment)
    if not (q_changed or f_changed):
        return url
    return urlunsplit((p.scheme, p.netloc, p.path, query, frag))


def is_password_manager(app_name: str | None, window_title: str | None = None) -> bool:
    hay = f"{app_name or ''} {window_title or ''}".lower()
    return any(pm in hay for pm in PASSWORD_MANAGERS)


SECRET_WINDOW_RE = re.compile(r"\.env\b|credential|secret|keychain", re.I)


def is_secret_window(window_title: str | None) -> bool:
    """Windows that show secret stores: .env files, credentials, secrets, keychains."""
    return bool(window_title) and bool(SECRET_WINDOW_RE.search(window_title))


def is_password_control(event: dict) -> bool:
    if event.get("is_password"):
        return True
    ct = str(event.get("control_type") or "").lower()
    if "password" in ct:
        return True
    return str(event.get("input_type") or "").lower() == "password"


def sanitize_event(event: dict) -> dict:
    """Return a copy of ``event`` that is safe to persist.

    Adds ``redacted`` = 1 when anything was removed.
    """
    ev = dict(event)
    reason = None
    if is_password_control(ev):
        reason = "password_control"
    elif is_password_manager(ev.get("app_name"), ev.get("window_title")):
        reason = "password_manager"
    elif is_secret_window(ev.get("window_title")):
        reason = "secret_window"
    elif is_sensitive_url(ev.get("url")):
        reason = "sensitive_domain"

    if reason:
        for f in TEXT_FIELDS:
            if ev.get(f):
                ev[f] = strip_url(ev[f]) if f == "url" else REDACTED
        ev["redacted"] = 1
        ev["redaction_reason"] = reason
        return ev

    changed = False
    if ev.get("url"):
        new = scrub_url_query(ev["url"])
        changed |= new != ev["url"]
        ev["url"] = new
    for f in TEXT_FIELDS:
        val = ev.get(f)
        if isinstance(val, str) and val:
            new, c = redact_text(val)
            ev[f] = new
            changed |= c
    ev["redacted"] = 1 if changed else int(ev.get("redacted") or 0)
    return ev
