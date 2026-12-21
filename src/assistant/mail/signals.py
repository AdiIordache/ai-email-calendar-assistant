"""Deterministic facts about an email, computed before any model call.

Pure functions of the parsed ``Email`` and the configuration. Everything here treats the
message as attacker-controlled: only what the receiving server vouches for is trusted.
"""

from __future__ import annotations

import re

from assistant.domain.models import AuthResult, Email, Signals


def compute_signals(
    email: Email,
    *,
    internal_domains: list[str],
    own_address: str,
    auth_serv_id: str = "mx.google.com",
) -> Signals:
    """Signals for one email.

    ``auth_serv_id`` names the receiving server whose Authentication-Results header is
    trusted; every other instance may have been written by the sender.
    """
    spf, dkim, dmarc = _authentication(
        email.headers.get("authentication-results", ""), auth_serv_id
    )
    return Signals(
        sender_domain=_domain_of(email.from_address),
        spf=spf,
        dkim=dkim,
        dmarc=dmarc,
    )


def _domain_of(address: str) -> str:
    return address.rpartition("@")[2] if "@" in address else ""


# --------------------------------------------------------------------------- authentication

_METHOD_RESULT = re.compile(r"([a-z0-9_-]+)(?:/[0-9]+)?\s*=\s*([a-z0-9_-]+)", re.IGNORECASE)
_FAILURES = frozenset({"fail", "softfail", "permerror"})


def _authentication(header: str, auth_serv_id: str) -> tuple[AuthResult, AuthResult, AuthResult]:
    """(spf, dkim, dmarc) from the first Authentication-Results instance whose authserv-id
    is ``auth_serv_id``. The receiving server adds its header on top, so the first trusted
    instance is the real one; later ones claiming the same id are forgeries."""
    for instance in header.split("\n"):
        segments = _segments(instance)
        authserv = segments[0].split()
        if authserv and authserv[0].lower() == auth_serv_id.lower():
            return _results(segments[1:])
    return AuthResult.NONE, AuthResult.NONE, AuthResult.NONE


def _segments(value: str) -> list[str]:
    """Split on ";" outside quoted strings, dropping (comments). Comments carry text such
    as ARC's "dmarc=pass" that must not be read as a result."""
    segments: list[str] = []
    current: list[str] = []
    depth = 0  # comment nesting
    quoted = escaped = False
    for char in value:
        if escaped:
            escaped = False
            if not depth:
                current.append(char)
        elif char == "\\" and (quoted or depth):
            escaped = True
            if not depth:
                current.append(char)
        elif quoted:
            current.append(char)
            quoted = char != '"'
        elif depth:
            depth += {"(": 1, ")": -1}.get(char, 0)
        elif char == "(":
            depth = 1
            current.append(" ")
        elif char == ";":
            segments.append("".join(current))
            current = []
        else:
            current.append(char)
            quoted = char == '"'
    segments.append("".join(current))
    return segments


def _results(resinfos: list[str]) -> tuple[AuthResult, AuthResult, AuthResult]:
    found: dict[str, list[str]] = {}
    for resinfo in resinfos:
        match = _METHOD_RESULT.match(resinfo.strip())
        if match:
            found.setdefault(match.group(1).lower(), []).append(match.group(2).lower())
    spf = [_spf_or_dkim(result) for result in found.get("spf", [])]
    dkim = [_spf_or_dkim(result) for result in found.get("dkim", [])]
    dmarc = [_dmarc(result) for result in found.get("dmarc", [])]
    return (
        spf[0] if spf else AuthResult.NONE,
        _any_pass(dkim),
        dmarc[0] if dmarc else AuthResult.NONE,
    )


def _spf_or_dkim(result: str) -> AuthResult:
    if result == "pass":
        return AuthResult.PASS
    return AuthResult.FAIL if result in _FAILURES else AuthResult.NONE


def _dmarc(result: str) -> AuthResult:
    return {"pass": AuthResult.PASS, "fail": AuthResult.FAIL}.get(result, AuthResult.NONE)


def _any_pass(results: list[AuthResult]) -> AuthResult:
    """Several DKIM signatures: one valid signature is enough."""
    for wanted in (AuthResult.PASS, AuthResult.FAIL):
        if wanted in results:
            return wanted
    return AuthResult.NONE
