"""Integration tests for replica receipt lookup against a real PostgreSQL.

Run with ``GB5305_TEST_DATABASE_URL`` pointing at a writable PostgreSQL 16
database (it creates and drops its own schema). The replica is modelled as the
same database restricted to a test schema by ``search_path``, and "the replica
is behind" is produced by rolling the replicated watermark back, so lag is a
reproducible state rather than a timing fluke. Tests skip when no database URL
is configured.
"""

import os
import uuid

import pytest
from sqlalchemy import create_engine, text

from src.models.tables import evidence, signings
from src.services import receipts, replica
from src.services.replica_db import open_view

URL = os.getenv("GB5305_TEST_DATABASE_URL")

pytestmark = pytest.mark.skipif(not URL, reason="set GB5305_TEST_DATABASE_URL to run integration tests")

TABLES = """
CREATE TABLE business_evidence (
    id integer PRIMARY KEY, run_id integer NOT NULL, report jsonb NOT NULL,
    digest text NOT NULL, reviewer text, review_note text, reviewed_at text);
CREATE TABLE evidence_signings (
    origin text NOT NULL, seq bigint NOT NULL, evidence_id integer NOT NULL,
    run_id integer NOT NULL, digest text NOT NULL, signer text NOT NULL,
    signed_at text NOT NULL, PRIMARY KEY (origin, seq), UNIQUE (evidence_id));
CREATE TABLE signing_counters (
    origin text PRIMARY KEY, last_seq bigint NOT NULL, updated_at text NOT NULL);
"""


@pytest.fixture()
def db():
    schema = f"it_{uuid.uuid4().hex[:12]}"
    bootstrap = create_engine(URL, pool_pre_ping=True)
    with bootstrap.begin() as conn:
        conn.exec_driver_sql(f"CREATE SCHEMA {schema}")
        for statement in TABLES.split(";"):
            if statement.strip():
                conn.exec_driver_sql(f"SET search_path = {schema}")
                conn.exec_driver_sql(statement)
    engine = create_engine(URL, pool_pre_ping=True,
                           connect_args={"options": f"-csearch_path={schema}"})
    yield engine, schema
    engine.dispose()
    with bootstrap.begin() as conn:
        conn.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
    bootstrap.dispose()


def sign(engine, evidence_id, digest, origin="primary", signer="reviewer"):
    with engine.begin() as conn:
        seq = conn.execute(text("""
            INSERT INTO signing_counters (origin, last_seq, updated_at) VALUES (:o, 1, 'now')
            ON CONFLICT (origin) DO UPDATE SET last_seq = signing_counters.last_seq + 1
            RETURNING last_seq
        """), {"o": origin}).scalar_one()
        record = {"origin": origin, "seq": seq, "evidence_id": evidence_id,
                  "run_id": 1, "digest": digest, "signer": signer,
                  "signed_at": "2026-11-28T01:00:00+00:00"}
        conn.execute(signings.insert().values(**record))
    return record


def store(engine, evidence_id, digest):
    with engine.begin() as conn:
        conn.execute(evidence.insert().values(id=evidence_id, run_id=evidence_id,
                                              report={"summary": "ok"}, digest=digest,
                                              reviewer="reviewer",
                                              reviewed_at="2026-11-28T01:00:00+00:00"))


def claims_from(record):
    return replica.ReceiptClaims.from_token_body(receipts.verify(receipts.issue(record, "key"), "key"))


def test_committed_signing_confirms_on_replica(db):
    engine, _ = db
    store(engine, 1, "a" * 64)
    record = sign(engine, 1, "a" * 64)
    with open_view(engine, 300) as view:
        decision = replica.resolve_receipt(view, 1, claims_from(record))
    assert decision.state == replica.CONFIRMED
    assert decision.payload()["evidence"]["digest"] == "a" * 64


def test_replica_pending_when_signing_not_yet_replayed(db):
    engine, _ = db
    store(engine, 1, "a" * 64)
    record = sign(engine, 1, "a" * 64)
    # Simulate lag: the replicated counter and signing row have not arrived.
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM evidence_signings"))
        conn.execute(text("UPDATE signing_counters SET last_seq = 0"))
    with open_view(engine, 300) as view:
        decision = replica.resolve_receipt(view, 1, claims_from(record))
    assert decision.state == replica.PENDING
    assert decision.retryable
    assert decision.payload()["state"] not in (replica.UNSIGNED, replica.ABSENT)


def test_replica_never_says_absent_for_receipt(db):
    engine, _ = db
    record = {"origin": "primary", "seq": 1, "evidence_id": 9, "run_id": 1,
              "digest": "b" * 64, "signer": "reviewer",
              "signed_at": "2026-11-28T01:00:00+00:00"}
    with open_view(engine, 300) as view:
        decision = replica.resolve_receipt(view, 9, claims_from(record))
    assert decision.state == replica.PENDING


def test_receipt_past_watermark_without_row_is_inconsistent(db):
    engine, _ = db
    store(engine, 1, "a" * 64)
    record = sign(engine, 1, "a" * 64)
    with engine.begin() as conn:
        conn.execute(text("DELETE FROM evidence_signings"))
    with open_view(engine, 300) as view:
        decision = replica.resolve_receipt(view, 1, claims_from(record))
    assert decision.state == replica.INCONSISTENT


def test_unsigned_lookup_absent_only_when_current(db):
    engine, _ = db
    with open_view(engine, 300) as view:
        assert view.freshness() == "authoritative"
        decision = replica.resolve_status(view, 123)
    assert decision.state == replica.ABSENT
    assert decision.status_code == 404


def test_signed_evidence_served_regardless_of_freshness(db):
    engine, _ = db
    store(engine, 1, "a" * 64)
    sign(engine, 1, "a" * 64)
    with open_view(engine, 300) as view:
        decision = replica.resolve_status(view, 1)
    assert decision.state == replica.CONFIRMED
