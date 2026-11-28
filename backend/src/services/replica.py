"""Decide what a read-only replica may answer for evidence lookups.

This module is deliberately free of database and web imports. The policy is
expressed against a small ``ReplicaView`` protocol so it can be exercised with
a fake, and the PostgreSQL adapter in ``replica_db.py`` supplies the real one.

States and their meaning
------------------------
confirmed   The replica has applied the signing named by the receipt and the
            stored evidence matches it. Only then is evidence returned.
pending     The replica cannot tell yet (it is behind, its position is unknown,
            or no replica is reachable). This is explicitly NOT "unsigned" and
            NOT "no such evidence"; callers should retry.
absent      The replica is authoritative/current for the data it holds and the
            evidence genuinely does not exist. A definite negative.
unsigned    The evidence exists but has no committed signing, and the replica
            is current enough for that to be a definite answer.
mismatch    A signed receipt disagrees with the signing ledger or the stored
            evidence. A definite integrity failure, never a negative.
inconsistent The ledger and evidence tables disagree in a way that forbids any
            conclusion (for example, a signing row without its evidence).
invalid_receipt The token is not an authentic receipt for this evidence.
unavailable The replica cannot take reads at all.
"""

from dataclasses import dataclass
from typing import Protocol

CONFIRMED = "confirmed"
PENDING = "pending"
ABSENT = "absent"
UNSIGNED = "unsigned"
MISMATCH = "mismatch"
INCONSISTENT = "inconsistent"
INVALID_RECEIPT = "invalid_receipt"
UNAVAILABLE = "unavailable"

#: Freshness values for which a negative answer is safe to give.
FRESH = frozenset({"authoritative", "current"})
RETRY_AFTER_SECONDS = 5


@dataclass(frozen=True)
class ReceiptClaims:
    evidence_id: int
    run_id: int
    digest: str
    signer: str
    signed_at: str
    seq: int
    origin: str

    @classmethod
    def from_token_body(cls, body):
        return cls(evidence_id=int(body["e"]), run_id=int(body["r"]), digest=body["d"],
                   signer=body["g"], signed_at=body["s"], seq=int(body["q"]), origin=body["o"])

    def public(self):
        return {"evidence_id": self.evidence_id, "run_id": self.run_id, "digest": self.digest,
                "signer": self.signer, "signed_at": self.signed_at, "seq": self.seq,
                "origin": self.origin}


@dataclass(frozen=True)
class SigningRecord:
    origin: str
    seq: int
    evidence_id: int
    run_id: int
    digest: str
    signer: str
    signed_at: str


@dataclass(frozen=True)
class EvidenceRecord:
    id: int
    run_id: int
    digest: str
    report: dict
    reviewer: str | None = None
    review_note: str | None = None
    reviewed_at: str | None = None

    def public(self):
        return {"id": self.id, "run_id": self.run_id, "digest": self.digest,
                "report": self.report, "reviewer": self.reviewer,
                "review_note": self.review_note, "reviewed_at": self.reviewed_at}


class ReplicaView(Protocol):
    def watermark(self, origin: str) -> int | None: ...
    def signing(self, origin: str, seq: int) -> SigningRecord | None: ...
    def signing_for_evidence(self, evidence_id: int) -> SigningRecord | None: ...
    def evidence(self, evidence_id: int) -> EvidenceRecord | None: ...
    def freshness(self) -> str: ...


@dataclass(frozen=True)
class Decision:
    state: str
    status_code: int
    message: str
    retryable: bool = False
    evidence: EvidenceRecord | None = None
    claims: ReceiptClaims | None = None
    detail: dict | None = None

    @property
    def can_serve(self):
        return self.state == CONFIRMED

    def payload(self):
        body = {"state": self.state, "can_serve": self.can_serve,
                "retryable": self.retryable, "message": self.message}
        if self.claims is not None:
            body["receipt"] = self.claims.public()
        if self.evidence is not None:
            body["evidence"] = self.evidence.public()
        if self.detail is not None:
            body["detail"] = self.detail
        return body

    def headers(self):
        headers = {"Cache-Control": "no-store"}
        if self.retryable:
            headers["Retry-After"] = str(RETRY_AFTER_SECONDS)
        return headers


def _pending(message, claims=None):
    return Decision(PENDING, 503, message, retryable=True, claims=claims)


def resolve_receipt(view: ReplicaView, identity: int, claims: ReceiptClaims) -> Decision:
    """Answer a lookup backed by a signed receipt.

    A valid receipt proves the signing was committed somewhere. Therefore this
    path never yields ``absent`` or ``unsigned``: when the replica cannot see
    the signing yet it answers ``pending``.
    """
    if claims.evidence_id != identity:
        return Decision(INVALID_RECEIPT, 422, "回执与所查证据编号不一致。", claims=claims)

    record = view.signing(claims.origin, claims.seq)
    if record is None:
        # The receipt is authentic but the replica has not applied that exact
        # signing. If the origin's watermark already moved past the sequence
        # yet the row is missing, that is an integrity fault; otherwise the
        # replica is simply behind, and we must not call it "unsigned".
        mark = view.watermark(claims.origin)
        if mark is not None and mark >= claims.seq:
            return Decision(INCONSISTENT, 409,
                            "副本已越过该签署序号却缺少签署台账，拒绝给出结论。", claims=claims)
        return _pending("副本尚未同步到该次签署，暂时无法确认；这不代表未签署。", claims)

    if record.evidence_id != claims.evidence_id or record.digest != claims.digest:
        return Decision(MISMATCH, 409, "回执与原签署台账不一致。", claims=claims)
    if (record.run_id != claims.run_id or record.signer != claims.signer):
        return Decision(MISMATCH, 409, "回执与原签署台账不一致。", claims=claims)

    stored = view.evidence(identity)
    if stored is None:
        return Decision(INCONSISTENT, 409,
                        "签署台账存在但证据缺失，拒绝判定为未签署。", claims=claims)
    if stored.digest != claims.digest:
        return Decision(MISMATCH, 409, "证据校验码与回执不一致。", claims=claims)
    return Decision(CONFIRMED, 200, "已在只读副本确认签署证据。", evidence=stored, claims=claims)


def resolve_status(view: ReplicaView, identity: int) -> Decision:
    """Answer an unsigned lookup that must stay honest about replica lag.

    Positive results are served whenever the replica holds them, even if the
    primary is unreachable. Negative results (``absent``/``unsigned``) are only
    given once freshness is established, otherwise the answer is ``pending``.
    """
    stored = view.evidence(identity)
    signed = view.signing_for_evidence(identity)

    if signed is not None and stored is None:
        return Decision(INCONSISTENT, 409, "签署台账存在但证据缺失，拒绝判定为未签署。")
    if signed is not None and stored is not None:
        if signed.digest != stored.digest:
            return Decision(MISMATCH, 409, "签署台账与证据校验码不一致。")
        return Decision(CONFIRMED, 200, "已在只读副本确认签署证据。", evidence=stored)

    fresh = view.freshness()
    if stored is not None:
        if fresh in FRESH:
            return Decision(UNSIGNED, 409, "证据已存在，但尚未签署。", evidence=stored)
        return _pending("证据已存在但签署状态尚未同步，暂时无法确认是否已签署。")
    if fresh in FRESH:
        return Decision(ABSENT, 404, "只读副本已确认没有该证据。")
    return _pending("副本可能落后，暂时无法确认该证据是否存在。")
