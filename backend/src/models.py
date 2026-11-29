from sqlalchemy import (
    JSON, BigInteger, Boolean, Column, ForeignKey, Index, Integer, MetaData, String, Table, Text,
)


metadata = MetaData()
users = Table(
    "users", metadata,
    Column("email", String(160), primary_key=True),
    Column("role", String(16), nullable=False),
    Column("password_hash", String(256), nullable=False),
)
inputs = Table(
    "input_batches", metadata,
    Column("id", String(36), primary_key=True),
    Column("label", String(100), nullable=False),
    Column("owner", String(160), ForeignKey("users.email"), nullable=False),
    Column("checksum", String(64), nullable=False),
    Column("payload", JSON, nullable=False),
    Column("is_demo", Boolean, nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
)
runs = Table(
    "runs", metadata,
    Column("id", String(36), primary_key=True),
    Column("input_id", String(36), ForeignKey("input_batches.id"), nullable=False),
    Column("actor", String(160), ForeignKey("users.email"), nullable=False),
    Column("status", String(16), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Column("finished_at_ms", BigInteger),
    Column("attempts", Integer, nullable=False),
    Column("claim", String(36)),
    Column("lease_at_ms", BigInteger),
    Column("error", Text),
    Index("runs_claim_order", "status", "created_at_ms"),
)
results = Table(
    "run_evidence", metadata,
    Column("run_id", String(36), ForeignKey("runs.id"), primary_key=True),
    Column("checksum", String(64), nullable=False),
    Column("evidence", JSON, nullable=False),
)
audits = Table(
    "audit_events", metadata,
    Column("id", String(36), primary_key=True),
    Column("actor", String(160), ForeignKey("users.email"), nullable=False),
    Column("action", String(24), nullable=False),
    Column("subject", String(36), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Index("audit_created", "created_at_ms"),
    Index("audit_subject_action", "subject", "action"),
)
handoff_packages = Table(
    "handoff_packages", metadata,
    Column("id", String(36), primary_key=True),
    Column("package_no", String(32), nullable=False, unique=True),
    Column("label", String(100), nullable=False),
    Column("owner", String(160), ForeignKey("users.email"), nullable=False),
    Column("cutoff_ms", BigInteger, nullable=False),
    Column("entry_count", Integer, nullable=False),
    Column("checksum", String(64), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Index("handoff_package_created", "created_at_ms"),
)
handoff_entries = Table(
    "handoff_entries", metadata,
    Column("id", String(36), primary_key=True),
    Column("package_id", String(36), ForeignKey("handoff_packages.id"), nullable=False),
    Column("run_id", String(36), ForeignKey("runs.id"), nullable=False, unique=True),
    Column("seq", Integer, nullable=False),
    Column("roster_checksum", String(64), nullable=False),
    Column("repeatable_checksum", String(64), nullable=False),
    Column("serializable_checksum", String(64), nullable=False),
    Column("checksum", String(64), nullable=False),
    Column("created_at_ms", BigInteger, nullable=False),
    Index("handoff_entry_order", "package_id", "seq", unique=True),
)
