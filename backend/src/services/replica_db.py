"""Read-only PostgreSQL adapter for the replica lookup policy.

Every read runs inside a single ``READ ONLY`` transaction on the replica
engine. Failures surface as :class:`ReplicaUnavailable` so the API can answer
``unavailable`` instead of raising a 500 or, worse, a negative.
"""

from contextlib import contextmanager

from sqlalchemy import text

from src.models.tables import evidence
from src.services.replica import EvidenceRecord, SigningRecord


class ReplicaUnavailable(RuntimeError):
    """The replica cannot serve reads right now."""


class PostgresReplicaView:
    def __init__(self, conn, max_lag_seconds):
        self._conn = conn
        self._max_lag_seconds = max_lag_seconds

    def _one(self, statement, params=None):
        return self._conn.execute(text(statement), params or {}).mappings().first()

    def watermark(self, origin):
        row = self._one("SELECT last_seq FROM signing_counters WHERE origin = :origin",
                        {"origin": origin})
        return int(row["last_seq"]) if row else None

    def signing(self, origin, seq):
        row = self._one("""
            SELECT origin, seq, evidence_id, run_id, digest, signer, signed_at
            FROM evidence_signings WHERE origin = :origin AND seq = :seq
        """, {"origin": origin, "seq": seq})
        return SigningRecord(**dict(row)) if row else None

    def signing_for_evidence(self, evidence_id):
        row = self._one("""
            SELECT origin, seq, evidence_id, run_id, digest, signer, signed_at
            FROM evidence_signings WHERE evidence_id = :evidence_id
        """, {"evidence_id": evidence_id})
        return SigningRecord(**dict(row)) if row else None

    def evidence(self, evidence_id):
        row = self._conn.execute(
            evidence.select().where(evidence.c.id == evidence_id)).mappings().first()
        if row is None:
            return None
        data = dict(row)
        return EvidenceRecord(id=data["id"], run_id=data["run_id"], digest=data["digest"],
                              report=data["report"], reviewer=data.get("reviewer"),
                              review_note=data.get("review_note"),
                              reviewed_at=data.get("reviewed_at"))

    def freshness(self):
        row = self._one("""
            SELECT pg_is_in_recovery() AS standby,
                   CASE WHEN pg_last_xact_replay_timestamp() IS NULL THEN NULL
                        ELSE EXTRACT(EPOCH FROM (now() - pg_last_xact_replay_timestamp()))
                   END AS lag_seconds
        """)
        if row is None:
            raise ReplicaUnavailable("无法读取副本状态。")
        if not row["standby"]:
            return "authoritative"
        if row["lag_seconds"] is None or float(row["lag_seconds"]) > self._max_lag_seconds:
            return "stale"
        return "current"


@contextmanager
def open_view(engine, max_lag_seconds):
    """Open a READ ONLY snapshot on the replica.

    A missing engine, a connection failure, or any read error raises
    :class:`ReplicaUnavailable`; callers must map that to a retryable response,
    never to a negative answer.
    """
    if engine is None:
        raise ReplicaUnavailable("未配置只读副本。")
    try:
        conn = engine.connect()
    except Exception as exc:  # noqa: BLE001 - any connect failure is "unavailable"
        raise ReplicaUnavailable("只读副本连接失败。") from exc
    transaction = None
    try:
        transaction = conn.begin()
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        yield PostgresReplicaView(conn, max_lag_seconds)
    except ReplicaUnavailable:
        raise
    except Exception as exc:  # noqa: BLE001
        raise ReplicaUnavailable("只读副本读取失败。") from exc
    finally:
        if transaction is not None:
            try:
                transaction.rollback()
            except Exception:  # noqa: BLE001
                pass
        conn.close()
