"""Replica-backed evidence lookup for the read-only switch-over path.

This router never touches the primary database: it verifies receipts with the
local HMAC key and reads only from the configured replica engine, so evidence
already replicated stays queryable while the primary is down.
"""

from fastapi import APIRouter, Depends, Header
from fastapi.responses import JSONResponse

from src.config.settings import RECEIPT_KEY, REPLICA_MAX_LAG_SECONDS, replica_engine
from src.services import receipts, replica
from src.services.replica_db import ReplicaUnavailable, open_view
from src.services.security import current_user

router = APIRouter()


def _respond(decision):
    return JSONResponse(decision.payload(), status_code=decision.status_code,
                        headers=decision.headers())


@router.get('/replica/evidence/{identity}')
def read_evidence(identity: int,
                  receipt: str | None = None,
                  x_evidence_receipt: str | None = Header(default=None),
                  _=Depends(current_user)):
    """Serve evidence from the read-only replica.

    Supply a receipt (query ``receipt`` or ``X-Evidence-Receipt`` header) to
    assert a known signing. Then only a confirmed signing is returned; a
    replica that has not applied it answers ``pending``, never ``unsigned`` or
    ``absent``. Without a receipt, a negative is only given when the replica is
    provably current.
    """
    token = x_evidence_receipt or receipt
    claims = None
    if token:
        try:
            claims = replica.ReceiptClaims.from_token_body(receipts.verify(token, RECEIPT_KEY))
        except (receipts.ReceiptError, ValueError, KeyError, TypeError) as exc:
            return _respond(replica.Decision(replica.INVALID_RECEIPT, 422,
                                             str(exc) or '回执无效。'))
    try:
        with open_view(replica_engine, REPLICA_MAX_LAG_SECONDS) as view:
            decision = (replica.resolve_receipt(view, identity, claims) if claims is not None
                        else replica.resolve_status(view, identity))
    except ReplicaUnavailable as exc:
        return _respond(replica.Decision(replica.UNAVAILABLE, 503, str(exc), retryable=True))
    return _respond(decision)
