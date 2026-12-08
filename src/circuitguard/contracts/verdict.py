"""Verification results and digest-bound, expiring release authorizations."""

from dataclasses import InitVar, dataclass, field
from datetime import UTC, datetime, timedelta
from enum import Enum
from hashlib import sha256
import hmac
import os
from typing import Any, Self
from uuid import uuid4

from ..ir.canonical import _Model, _digest, _load, canonical_json
from ..ir.eco_patch import NeedEvidence


DEFAULT_HMAC_KEY_ENV = "CIRCUITGUARD_ORACLE_HMAC_KEY"
_ISSUER = "circuitguard.oracle_verifier"


class VerdictStatus(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNKNOWN = "UNKNOWN"


@dataclass
class CheckRecord(_Model):
    check_id: str
    category: str
    status: VerdictStatus
    message: str
    details: dict[str, Any] = field(default_factory=dict)


def _timestamp(text: str) -> datetime:
    instant = datetime.fromisoformat(text)
    if instant.utcoffset() is None:
        raise ValueError("release timestamps must include a timezone")
    return instant


@dataclass(frozen=True)
class ReleaseToken(_Model):
    token_id: str
    baseline_digest: str
    patch_digest: str
    verdict: str
    issued_at: str
    expires_at: str
    payload_sha256: str
    signature_hmac_sha256: str
    issuer: str = _ISSUER

    def __post_init__(self):
        super().__post_init__()
        for name in ("baseline_digest", "patch_digest", "payload_sha256", "signature_hmac_sha256"):
            _digest(name, getattr(self, name))
        if self.verdict != "PASS":
            raise ValueError("release token verdict must be PASS")
        if _timestamp(self.expires_at) <= _timestamp(self.issued_at):
            raise ValueError("expires_at must be later than issued_at")


def _key(secret_key: str | None) -> bytes:
    key = os.environ.get(DEFAULT_HMAC_KEY_ENV) if secret_key is None else secret_key
    if not isinstance(key, str) or not key.strip():
        raise ValueError(f"provide a non-empty secret_key or set {DEFAULT_HMAC_KEY_ENV}")
    return key.encode("utf-8")


def _sign(payload: dict, key: bytes) -> tuple[str, str]:
    message = canonical_json(payload).encode("utf-8")
    return sha256(message).hexdigest(), hmac.new(key, message, sha256).hexdigest()


def issue_release_token(baseline_digest: str, patch_digest: str, *,
                        secret_key: str | None = None, ttl_seconds: int = 3600) -> ReleaseToken:
    _digest("baseline_digest", baseline_digest)
    _digest("patch_digest", patch_digest)
    if type(ttl_seconds) is not int or ttl_seconds <= 0:
        raise ValueError("ttl_seconds must be a positive integer")
    key = _key(secret_key)
    now = datetime.now(UTC)
    payload = dict(token_id=str(uuid4()), baseline_digest=baseline_digest, patch_digest=patch_digest,
                   verdict="PASS", issued_at=now.isoformat(),
                   expires_at=(now + timedelta(seconds=ttl_seconds)).isoformat(), issuer=_ISSUER)
    digest, signature = _sign(payload, key)
    return ReleaseToken(**payload, payload_sha256=digest, signature_hmac_sha256=signature)


def verify_release_token(token: ReleaseToken | dict[str, Any] | None, baseline_digest: str,
                         patch_digest: str, *, secret_key: str | None = None,
                         check_expiry: bool = True) -> tuple[bool, str]:
    """Authenticate first, then check binding and lifetime. Never supply a default key."""
    try:
        if type(check_expiry) is not bool:
            raise TypeError("check_expiry must be a bool")
        if isinstance(token, dict):
            token = ReleaseToken.from_dict(token)
        if not isinstance(token, ReleaseToken):
            return False, "missing or invalid release token"
        _digest("baseline_digest", baseline_digest)
        _digest("patch_digest", patch_digest)
        payload = token.to_dict()
        claimed_hash = payload.pop("payload_sha256")
        claimed_sig = payload.pop("signature_hmac_sha256")
        digest, signature = _sign(payload, _key(secret_key))
        if not hmac.compare_digest(claimed_sig, signature):
            return False, "invalid token signature"
        if not hmac.compare_digest(claimed_hash, digest):
            return False, "invalid token payload digest"
        if token.baseline_digest != baseline_digest or token.patch_digest != patch_digest:
            return False, "token does not match baseline or patch digest"
        now = datetime.now(UTC)
        if now < _timestamp(token.issued_at):
            return False, "token is not yet valid"
        if check_expiry and now >= _timestamp(token.expires_at):
            return False, "token has expired"
        return True, "OK"
    except (ValueError, TypeError, OverflowError) as exc:
        return False, str(exc)


@dataclass
class VerificationVerdict(_Model):
    status: VerdictStatus
    baseline_digest: str
    patch_digest: str
    checks: list[CheckRecord] = field(default_factory=list)
    violations: list[str] = field(default_factory=list)
    need_evidence: list[NeedEvidence] = field(default_factory=list)
    release_token: ReleaseToken | None = None
    # Local verification context, never read from or written to the wire.
    secret_key: InitVar[str | None] = field(default=None, kw_only=True)

    def __post_init__(self, secret_key):
        super().__post_init__()
        _digest("baseline_digest", self.baseline_digest)
        _digest("patch_digest", self.patch_digest)
        if self.status is VerdictStatus.PASS:
            ok, reason = verify_release_token(self.release_token, self.baseline_digest,
                                              self.patch_digest, secret_key=secret_key)
            if not ok:
                raise ValueError(f"PASS requires a valid release token: {reason}")
        elif self.release_token is not None:
            raise ValueError("only a PASS verdict may contain a release token")

    @classmethod
    def from_dict(cls, data: dict[str, Any], *, secret_key: str | None = None) -> Self:
        return cls._from_dict(data, secret_key=secret_key)

    @classmethod
    def from_json(cls, text: str, *, secret_key: str | None = None) -> Self:
        return cls.from_dict(_load(text), secret_key=secret_key)
