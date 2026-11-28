import hashlib
import uuid

from fastapi import HTTPException
from sqlalchemy import and_, or_, select
from sqlalchemy.exc import IntegrityError

from src.config.settings import RECEIPT_KEY, SIGNING_ORIGIN, cache, engine
from src.constants.workflow import Status
from src.models.tables import audit, cases, evidence, runs, signings, signing_counters
from src.services import domain, receipts
from src.utils.encoding import canonical
from src.utils.time import utc_time


def log(conn, actor, action, reference):
    conn.execute(audit.insert().values(actor=actor, action=action, reference=str(reference), created_at=utc_time()))


def recent(table):
    with engine.connect() as conn:
        return [dict(row) for row in conn.execute(select(table).order_by(table.c.id.desc()).limit(100)).mappings()]


def found(conn, table, identity):
    row = conn.execute(select(table).where(table.c.id == identity)).mappings().first()
    if row is None:
        raise HTTPException(404, '找不到该记录')
    return dict(row)


def make_case(title, payload, actor):
    title = title.strip()
    if not title:
        raise HTTPException(422, '档案名称不能为空')
    try:
        if len(canonical(payload)) > 512 * 1024:
            raise ValueError('业务输入超过 512 KiB')
        if callable(getattr(domain, 'validate', None)):
            domain.validate(payload)
    except (ValueError, TypeError) as exc:
        raise HTTPException(422, str(exc)) from None
    with engine.begin() as conn:
        case_id = conn.execute(cases.insert().values(slug=uuid.uuid4().hex, title=title, payload=payload,
                               author=actor, created_at=utc_time())).inserted_primary_key[0]
        log(conn, actor, 'create_case', case_id)
        return found(conn, cases, case_id)


def enqueue(case_id, actor):
    with engine.begin() as conn:
        found(conn, cases, case_id)
        run_id = conn.execute(runs.insert().values(case_id=case_id, status=Status.QUEUED,
                              owner=actor, created_at=utc_time())).inserted_primary_key[0]
        log(conn, actor, 'enqueue', run_id)
        result = found(conn, runs, run_id)
    try:
        cache.lpush('worker:wake', 'queued')
        cache.ltrim('worker:wake', 0, 99)
    except Exception:
        # The durable database queue is polled even if Redis is temporarily unavailable.
        pass
    return result


def claim():
    ready = or_(runs.c.status == Status.QUEUED,
                and_(runs.c.status == Status.RUNNING, runs.c.started_at < utc_time(-600)))
    with engine.begin() as conn:
        run = conn.execute(select(runs.c.id, runs.c.case_id).where(ready).order_by(runs.c.id)
                           .limit(1).with_for_update(skip_locked=True)).first()
        if not run:
            return None
        token = str(uuid.uuid4())
        conn.execute(runs.update().where(runs.c.id == run.id).values(
            started_at=utc_time(), status=Status.RUNNING, attempt_token=token))
        return run.id, token, found(conn, cases, run.case_id)['payload']


def finish(run_id, token, result=None, error=None):
    digest = hashlib.sha256(canonical(result)).hexdigest() if result is not None else None
    status = Status.FAILED if error else Status.COMPLETE
    with engine.begin() as conn:
        count = conn.execute(runs.update().where(runs.c.id == run_id,
                        runs.c.attempt_token == token, runs.c.status == Status.RUNNING)
                        .values(status=status, finished_at=utc_time(), error=error)).rowcount
        if not count:
            return
        if result is not None:
            conn.execute(evidence.insert().values(run_id=run_id, report=result, digest=digest))
        log(conn, 'worker', status.value, run_id)


def review(identity, note, actor):
    note = note.strip()
    if not note:
        raise HTTPException(422, '复核意见不能为空')
    with engine.begin() as conn:
        found(conn, evidence, identity)
        count = conn.execute(evidence.update().where(evidence.c.id == identity, evidence.c.reviewed_at.is_(None))
                            .values(review_note=note, reviewer=actor, reviewed_at=utc_time())).rowcount
        if count != 1:
            raise HTTPException(409, '该证据已经复核')
        record = _record_signing(conn, identity, actor)
        log(conn, actor, 'review', identity)
        signed = found(conn, evidence, identity)
        # The receipt is issued from the committed values only after
        # ``engine.begin`` exits, so a failed commit can never leak a receipt.
    return {**signed, 'signing': found_row(record), 'receipt': receipts.issue(record, RECEIPT_KEY)}


def found_row(record):
    return {key: record[key] for key in ('evidence_id', 'run_id', 'digest', 'signer',
                                         'signed_at', 'seq', 'origin')}


def _next_seq(conn, now):
    """Return the next gap-free sequence for this origin, inside the caller's tx.

    The counter row is locked so concurrent signings serialize. The new row and
    its signing are committed together, so the replicated counter never runs
    ahead of a signing row the replica could later fail to find.
    """
    for _ in range(3):
        current = conn.execute(
            select(signing_counters.c.last_seq)
            .where(signing_counters.c.origin == SIGNING_ORIGIN)
            .with_for_update()).scalar_one_or_none()
        if current is not None:
            seq = int(current) + 1
            conn.execute(signing_counters.update()
                         .where(signing_counters.c.origin == SIGNING_ORIGIN)
                         .values(last_seq=seq, updated_at=now))
            return seq
        try:
            with conn.begin_nested():
                conn.execute(signing_counters.insert().values(
                    origin=SIGNING_ORIGIN, last_seq=1, updated_at=now))
            return 1
        except IntegrityError:
            # Another signing created the counter between our select and insert;
            # retry so we lock and increment the row it just made.
            continue
    raise RuntimeError('无法分配签署序号，请重试。')


def _record_signing(conn, identity, actor, signed_at=None):
    data = found(conn, evidence, identity)
    now = utc_time()
    record = {'origin': SIGNING_ORIGIN, 'seq': _next_seq(conn, now), 'evidence_id': identity,
              'run_id': data['run_id'], 'digest': data['digest'], 'signer': actor,
              'signed_at': signed_at or now}
    conn.execute(signings.insert().values(**record))
    return record


def receipt_for(identity):
    """Return the stored signing and its receipt for an already signed row.

    Signings made before the ledger existed are backfilled here (using their
    original reviewer and review time) so an old signed evidence still yields a
    receipt. An unsigned evidence never yields one.
    """
    with engine.begin() as conn:
        signed = found(conn, evidence, identity)
        if not signed.get('reviewed_at'):
            raise HTTPException(409, '该证据尚未签署，没有可出具的回执')
        record = conn.execute(
            select(signings).where(signings.c.evidence_id == identity)
            .with_for_update()).mappings().first()
        if record is None:
            record = _record_signing(conn, identity, signed['reviewer'],
                                     signed_at=signed['reviewed_at'])
        record = dict(record)
    return {**signed, 'signing': found_row(record), 'receipt': receipts.issue(record, RECEIPT_KEY)}
