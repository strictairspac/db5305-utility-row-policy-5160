from sqlalchemy import (JSON, BigInteger, Column, ForeignKey, Integer,
                        MetaData, PrimaryKeyConstraint, String, Table, Text,
                        UniqueConstraint)

schema = MetaData()
users = Table('accounts', schema,
    Column('id', Integer, primary_key=True),
    Column('username', String(40), nullable=False, unique=True),
    Column('password_hash', String(200), nullable=False),
    Column('role', String(20), nullable=False))
cases = Table('business_cases', schema,
    Column('id', Integer, primary_key=True),
    Column('slug', String(64), nullable=False, unique=True),
    Column('title', String(120), nullable=False),
    Column('payload', JSON, nullable=False),
    Column('author', String(40), nullable=False),
    Column('created_at', String(32), nullable=False))
runs = Table('business_runs', schema,
    Column('id', Integer, primary_key=True),
    Column('case_id', ForeignKey('business_cases.id'), nullable=False, index=True),
    Column('status', String(20), nullable=False, index=True),
    Column('owner', String(40), nullable=False),
    Column('attempt_token', String(36)),
    Column('started_at', String(32)),
    Column('finished_at', String(32)),
    Column('created_at', String(32), nullable=False),
    Column('error', Text))
evidence = Table('business_evidence', schema,
    Column('id', Integer, primary_key=True),
    Column('run_id', ForeignKey('business_runs.id'), nullable=False, unique=True),
    Column('report', JSON, nullable=False),
    Column('digest', String(64), nullable=False),
    Column('reviewer', String(40)),
    Column('review_note', String(500)),
    Column('reviewed_at', String(32)))
audit = Table('audit_events', schema,
    Column('id', Integer, primary_key=True),
    Column('actor', String(40), nullable=False),
    Column('action', String(32), nullable=False),
    Column('reference', String(50), nullable=False),
    Column('created_at', String(32), nullable=False))
# Append-only signing ledger. ``origin`` names the signing deployment and
# ``seq`` is gap-free per origin, assigned inside the signing transaction.
# A receipt is only minted after that transaction commits, so a receipt can
# never point past a durable signing.
signings = Table('evidence_signings', schema,
    Column('origin', String(64), nullable=False),
    Column('seq', BigInteger, nullable=False),
    Column('evidence_id', ForeignKey('business_evidence.id'), nullable=False),
    Column('run_id', ForeignKey('business_runs.id'), nullable=False),
    Column('digest', String(64), nullable=False),
    Column('signer', String(40), nullable=False),
    Column('signed_at', String(32), nullable=False),
    PrimaryKeyConstraint('origin', 'seq', name='pk_evidence_signings'),
    UniqueConstraint('evidence_id', name='uq_evidence_signings_evidence'))
# Per-origin high-water mark. The counter row is written in the same
# transaction as every signing row, so replicas can use the replicated
# counter as "how far this origin has been applied here".
signing_counters = Table('signing_counters', schema,
    Column('origin', String(64), primary_key=True),
    Column('last_seq', BigInteger, nullable=False),
    Column('updated_at', String(32), nullable=False))
