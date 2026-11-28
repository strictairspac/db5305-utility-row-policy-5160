"""Unit tests for the replica lookup policy, using an in-memory fake view."""

import pytest

from src.services import receipts, replica


def make_claims(evidence_id=1, run_id=2, digest="a" * 64, signer="reviewer",
                signed_at="2026-11-28T01:00:00+00:00", seq=4, origin="primary"):
    return replica.ReceiptClaims(evidence_id=evidence_id, run_id=run_id, digest=digest,
                                 signer=signer, signed_at=signed_at, seq=seq, origin=origin)


class FakeView:
    def __init__(self, watermark=None, signings=(), evidence=None, freshness="current"):
        self._watermark = watermark
        self._signings = list(signings)
        self._evidence = dict(evidence or {})
        self._freshness = freshness

    def watermark(self, origin):
        return None if self._watermark is None else self._watermark.get(origin)

    def signing(self, origin, seq):
        for row in self._signings:
            if row.origin == origin and row.seq == seq:
                return row
        return None

    def signing_for_evidence(self, evidence_id):
        for row in self._signings:
            if row.evidence_id == evidence_id:
                return row
        return None

    def evidence(self, evidence_id):
        return self._evidence.get(evidence_id)

    def freshness(self):
        return self._freshness


def ev(identity=1, digest="a" * 64, run_id=2):
    return replica.EvidenceRecord(id=identity, run_id=run_id, digest=digest,
                                  report={"summary": "ok", "metrics": {}, "sections": []})


def sig(seq=4, evidence_id=1, digest="a" * 64, run_id=2, signer="reviewer", origin="primary"):
    return replica.SigningRecord(origin=origin, seq=seq, evidence_id=evidence_id,
                                 run_id=run_id, digest=digest, signer=signer,
                                 signed_at="2026-11-28T01:00:00+00:00")


# --- receipt path ---------------------------------------------------------

def test_receipt_confirmed_when_replica_applied_signing():
    view = FakeView(watermark={"primary": 4}, signings=[sig()], evidence={1: ev()})
    decision = replica.resolve_receipt(view, 1, make_claims())
    assert decision.state == replica.CONFIRMED
    assert decision.can_serve
    assert decision.status_code == 200
    assert decision.payload()["evidence"]["id"] == 1


def test_receipt_behind_watermark_is_pending_not_unsigned():
    # Signing seq=4 committed on the primary; the replica has applied only up
    # to seq=3 and holds no row for the receipt's signing yet.
    view = FakeView(watermark={"primary": 3}, signings=[], evidence={1: ev()})
    decision = replica.resolve_receipt(view, 1, make_claims(seq=4))
    assert decision.state == replica.PENDING
    assert decision.retryable
    assert decision.status_code == 503
    assert decision.headers()["Retry-After"] == "5"


def test_receipt_unknown_watermark_is_pending():
    view = FakeView(watermark=None, signings=[], evidence={})
    decision = replica.resolve_receipt(view, 1, make_claims())
    assert decision.state == replica.PENDING
    assert decision.payload()["can_serve"] is False


def test_receipt_never_reports_absent_or_unsigned_even_without_evidence():
    for watermark in (None, {"primary": 1}):
        view = FakeView(watermark=watermark, signings=[], evidence={})
        decision = replica.resolve_receipt(view, 1, make_claims())
        assert decision.state == replica.PENDING


def test_receipt_missing_row_past_watermark_is_inconsistent():
    view = FakeView(watermark={"primary": 9}, signings=[], evidence={})
    decision = replica.resolve_receipt(view, 1, make_claims())
    assert decision.state == replica.INCONSISTENT
    assert decision.status_code == 409


def test_receipt_digest_mismatch_is_definite_failure():
    view = FakeView(watermark={"primary": 4}, signings=[sig(digest="b" * 64)], evidence={1: ev()})
    decision = replica.resolve_receipt(view, 1, make_claims())
    assert decision.state == replica.MISMATCH


def test_receipt_signing_with_row_but_missing_evidence_is_inconsistent():
    view = FakeView(watermark={"primary": 4}, signings=[sig()], evidence={})
    decision = replica.resolve_receipt(view, 1, make_claims())
    assert decision.state == replica.INCONSISTENT


def test_receipt_stored_evidence_digest_mismatch_is_mismatch():
    view = FakeView(watermark={"primary": 4}, signings=[sig()], evidence={1: ev(digest="c" * 64)})
    decision = replica.resolve_receipt(view, 1, make_claims())
    assert decision.state == replica.MISMATCH


def test_receipt_for_other_identity_is_invalid():
    view = FakeView(watermark={"primary": 4}, signings=[sig()], evidence={1: ev()})
    decision = replica.resolve_receipt(view, 2, make_claims(evidence_id=1))
    assert decision.state == replica.INVALID_RECEIPT


def test_receipt_from_other_origin_does_not_confirm():
    # A receipt minted before switchover names the old origin; if the new
    # replica has no such origin watermark, it must stay pending rather than
    # borrow the new origin's progress.
    view = FakeView(watermark={"primary-new": 10}, signings=[sig(origin="primary-new")],
                    evidence={1: ev()})
    decision = replica.resolve_receipt(view, 1, make_claims(origin="primary-old"))
    assert decision.state == replica.PENDING


# --- unsigned status path -------------------------------------------------

def test_status_signed_fresh_is_confirmed():
    view = FakeView(signings=[sig()], evidence={1: ev()}, freshness="current")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.CONFIRMED


def test_status_signed_served_even_when_stale():
    # Primary down, replica behind but holds the signing: still serve it.
    view = FakeView(signings=[sig()], evidence={1: ev()}, freshness="stale")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.CONFIRMED
    assert decision.can_serve


def test_status_unsigned_evidence_signed_state_is_unsignaled_when_current():
    view = FakeView(signings=[], evidence={1: ev()}, freshness="authoritative")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.UNSIGNED


def test_status_unsigned_evidence_when_stale_is_pending():
    view = FakeView(signings=[], evidence={1: ev()}, freshness="stale")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.PENDING


def test_status_absent_when_replica_authoritative():
    view = FakeView(signings=[], evidence={}, freshness="authoritative")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.ABSENT
    assert decision.status_code == 404


def test_status_absent_when_replica_current_and_lag_bounded():
    view = FakeView(signings=[], evidence={}, freshness="current")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.ABSENT


def test_status_missing_evidence_but_signing_present_is_inconsistent():
    view = FakeView(signings=[sig()], evidence={}, freshness="current")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.INCONSISTENT


def test_status_signing_digest_mismatch_is_mismatch():
    view = FakeView(signings=[sig(digest="b" * 64)], evidence={1: ev()}, freshness="current")
    decision = replica.resolve_status(view, 1)
    assert decision.state == replica.MISMATCH


# --- receipt token --------------------------------------------------------

def test_receipt_roundtrip_and_tamper():
    record = {"evidence_id": 7, "run_id": 8, "digest": "d" * 64, "signer": "reviewer",
              "signed_at": "2026-11-28T01:00:00+00:00", "seq": 2, "origin": "primary"}
    token = receipts.issue(record, "secret")
    body = receipts.verify(token, "secret")
    claims = replica.ReceiptClaims.from_token_body(body)
    assert claims == make_claims(evidence_id=7, run_id=8, digest="d" * 64, seq=2)
    tampered = token[:-1] + ("A" if token[-1] != "A" else "B")
    with pytest.raises(receipts.ReceiptError):
        receipts.verify(tampered, "secret")


def test_receipt_accepts_rotated_key():
    record = {"evidence_id": 1, "run_id": 2, "digest": "a" * 64, "signer": "reviewer",
              "signed_at": "2026-11-28T01:00:00+00:00", "seq": 1, "origin": "primary"}
    token = receipts.issue(record, "old")
    assert receipts.verify(token, ["new", "old"])["e"] == 1
    with pytest.raises(receipts.ReceiptError):
        receipts.verify(token, ["new", "other"])


def test_receipt_rejects_malformed():
    for token in ("", "not-a-token", "a.b", "x.y.z"):
        with pytest.raises(receipts.ReceiptError):
            receipts.verify(token, "secret")
