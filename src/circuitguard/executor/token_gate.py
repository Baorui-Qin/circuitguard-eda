"""Fail-closed release-token validation for ECO execution."""

from typing import Any

from ..contracts.verdict import ReleaseToken, verify_release_token
from ..ir.eco_patch import EcoPatch


class ReleaseTokenError(PermissionError):
    """Raised when an ECO is not authorized by a valid release token."""


def require_valid_release_token(
    token: ReleaseToken | dict[str, Any] | None,
    *,
    baseline_digest: str,
    patch: EcoPatch | dict[str, Any],
    secret_key: str | None = None,
    check_expiry: bool = True,
) -> ReleaseToken:
    """Authenticate and validate a token before any execution side effects."""
    try:
        if isinstance(patch, dict):
            patch = EcoPatch.from_dict(patch)
        if not isinstance(patch, EcoPatch):
            raise TypeError("patch must be an EcoPatch or object")
        valid, reason = verify_release_token(
            token,
            baseline_digest,
            patch.compute_digest(),
            secret_key=secret_key,
            check_expiry=check_expiry,
        )
        if not valid:
            raise ReleaseTokenError(reason)
        if isinstance(token, dict):
            token = ReleaseToken.from_dict(token)
        if not isinstance(token, ReleaseToken):
            raise ReleaseTokenError("missing or invalid release token")
        return token
    except ReleaseTokenError:
        raise
    except (TypeError, ValueError, OverflowError) as exc:
        raise ReleaseTokenError(str(exc)) from exc
