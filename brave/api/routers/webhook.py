"""POST /webhook/error-report — community error report endpoint (CNTR-02, T-02-01).

SECURITY:
  - Signed request: X-Webhook-Timestamp (unix seconds) + X-Webhook-Signature
    ("sha256=<hex>", HMAC-SHA256 with BRAVE_WEBHOOK_SECRET over "<timestamp>." + the raw body).
    The raw body is read and verified BEFORE any JSON parse; a timestamp more than
    300 s from now is refused (replay window).
  - Transition: while BRAVE_WEBHOOK_ALLOW_LEGACY_SECRET is true, the old static
    X-Webhook-Secret alone is also accepted. When both arrive, the signature decides.
  - Every comparison is hmac.compare_digest (constant time).
  - 401 returned BEFORE any DB work or rate-limit increment; the 401 log carries only the
    reason, never the secret or the signature.
  - Rate limiting: 10 requests/minute per IP (Redis counter)
  - source_ref validated against active MarRecord (404 on miss, not 500)
"""

import hashlib
import hmac
import time

import structlog
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from fastapi.exceptions import RequestValidationError
from pydantic import BaseModel, ValidationError
from redis import Redis
from sqlalchemy.orm import Session

from brave.api.deps import get_db, get_redis, get_webhook_config
from brave.config.settings import WebhookConfig
from brave.core.mar.service import reopen_from_error_report
from brave.observability.audit import write_audit

logger = structlog.get_logger(__name__)

router = APIRouter()

# Rate limit: 10 requests per minute per IP
RATE_LIMIT_MAX = 10
RATE_LIMIT_WINDOW = 60  # seconds


class ErrorReportRequest(BaseModel):
    """Request body for the error-report webhook.

    source_ref: Canonical source reference identifying the Mar record
                to reopen into the review DLQ.
    """

    source_ref: str


def _check_rate_limit(redis: Redis, ip: str) -> None:
    """Enforce per-IP rate limit (10 requests/minute).

    Raises HTTPException 429 if limit exceeded.
    Note: Rate limit is checked AFTER secret verification to prevent
    rate-limit oracles from leaking valid IP information to unauthenticated callers.
    """
    key = f"brave:webhook:ratelimit:{ip}"
    count = redis.incr(key)
    if count == 1:
        redis.expire(key, RATE_LIMIT_WINDOW)
    if count > RATE_LIMIT_MAX:
        raise HTTPException(
            status_code=429,
            detail="Rate limit exceeded. Maximum 10 error reports per minute.",
        )


def signature_of(secret: str, timestamp: str, raw: bytes) -> str:
    """``sha256=<hex>`` of ``"<timestamp>." + raw`` keyed with ``secret``."""
    mac = hmac.new(secret.encode(), timestamp.encode() + b"." + raw, hashlib.sha256)
    return "sha256=" + mac.hexdigest()


def _reject(reason: str, request: Request) -> HTTPException:
    logger.warning(
        "webhook_auth_failed",
        reason=reason,
        ip=request.client.host if request.client else "unknown",
    )
    return HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Unauthorized")


async def authenticated_body(
    request: Request,
    x_webhook_timestamp: str | None = Header(None, alias="X-Webhook-Timestamp"),
    x_webhook_signature: str | None = Header(None, alias="X-Webhook-Signature"),
    x_webhook_secret: str | None = Header(None, alias="X-Webhook-Secret"),
    webhook_config: WebhookConfig = Depends(get_webhook_config),
) -> bytes:
    """The raw request body, once the caller is authenticated (401 otherwise)."""
    secret = webhook_config.secret
    if not secret:
        raise _reject("secret_not_configured", request)
    raw = await request.body()
    if x_webhook_signature or x_webhook_timestamp:
        try:
            ts = int(x_webhook_timestamp or "")
        except ValueError:
            raise _reject("bad_timestamp", request) from None
        if abs(time.time() - ts) > webhook_config.max_skew_seconds:
            raise _reject("timestamp_out_of_window", request)
        expected = signature_of(secret, x_webhook_timestamp or "", raw)
        if not hmac.compare_digest((x_webhook_signature or "").encode(), expected.encode()):
            raise _reject("bad_signature", request)
        return raw
    if not webhook_config.allow_legacy_secret:
        raise _reject("signature_required", request)
    if not x_webhook_secret or not hmac.compare_digest(x_webhook_secret.encode(), secret.encode()):
        raise _reject("bad_legacy_secret", request)
    return raw


@router.post("/webhook/error-report", status_code=202)
def error_report(
    request: Request,
    raw: bytes = Depends(authenticated_body),
    db: Session = Depends(get_db),
    redis: Redis = Depends(get_redis),
) -> dict:
    """Reopen a published MarRecord into the review DLQ via community error report.

    Body: {"source_ref": "mtur:BA:123"}. Authenticated by ``authenticated_body`` (signature,
    or the legacy secret during the transition) before the body is parsed.

    Returns:
        202 Accepted with {"status": "accepted", "source_ref": ..., "rio_id": ...}
        401 if the signature / legacy secret is missing, wrong or out of the time window
        404 if source_ref not found in active Mar records
        422 if the body is not {"source_ref": str}
        429 if rate limit exceeded

    Note: Returns 202 even if the record is already in DLQ (idempotent).
    """
    try:
        body = ErrorReportRequest.model_validate_json(raw)
    except ValidationError as exc:
        raise RequestValidationError(exc.errors()) from None

    # Rate limit check (after authentication)
    client_ip = request.client.host if request.client else "unknown"
    _check_rate_limit(redis, client_ip)

    # Find and reopen the MarRecord
    rio = reopen_from_error_report(db, body.source_ref)
    if rio is None:
        raise HTTPException(
            status_code=404,
            detail=f"No active MarRecord found for source_ref '{body.source_ref}'",
        )

    # Audit log
    write_audit(
        session=db,
        action="error_report_received",
        entity_type=rio.entity_type,
        record_id=rio.id,
        after_state={"routing": "dlq", "dlq_reason": "community_error_report"},
        actor="webhook",
    )

    return {
        "status": "accepted",
        "source_ref": body.source_ref,
        "rio_id": str(rio.id),
    }
