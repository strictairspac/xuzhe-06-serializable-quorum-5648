import os

# 必须在导入应用代码前设置好配置（src.config 在导入时读取环境变量）。
os.environ.setdefault("COMPOSE_PROJECT_NAME", "handoff-test")
os.environ.setdefault("JWT_SECRET", "handoff-test-secret-which-is-long-enough-0123456789")
os.environ.setdefault("REDIS_URL", "redis://localhost:6379/0")
os.environ.setdefault("DEMO_PASSWORD", "Xuzhe-lab-2026")
os.environ.setdefault("SEED_DEMO", "false")
os.environ.setdefault("DB_DRIVER", "postgresql+psycopg")
os.environ.setdefault("DB_USER", "scenario")
os.environ.setdefault("DB_PASSWORD", "")
os.environ.setdefault("DB_NAME", "handoff_test")
os.environ.setdefault("DB_HOST_OVERRIDE", "localhost")

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from src import database
from src.encoding import checksum, new_id, now_ms
from src.models import audits, handoff_entries, handoff_packages, inputs, results, runs, users
from src.security.passwords import hash_password
from src.security.tokens import issue


@pytest.fixture(scope="session")
def admin_engine():
    # 连接维护库，自动重建一个干净的测试库。
    admin_url = URL.create(
        os.environ["DB_DRIVER"],
        username=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"] or None,
        host=os.environ["DB_HOST_OVERRIDE"],
        database="scenario",
    )
    engine = create_engine(admin_url, isolation_level="AUTOCOMMIT")
    with engine.connect() as conn:
        conn.execute(text("DROP DATABASE IF EXISTS handoff_test"))
        conn.execute(text("CREATE DATABASE handoff_test"))
    engine.dispose()

    test_url = URL.create(
        os.environ["DB_DRIVER"],
        username=os.environ["DB_USER"],
        password=os.environ["DB_PASSWORD"] or None,
        host=os.environ["DB_HOST_OVERRIDE"],
        database="handoff_test",
    )
    test_engine = create_engine(test_url)
    yield test_engine
    test_engine.dispose()


@pytest.fixture()
def db(admin_engine, monkeypatch):
    # 把应用全局 engine 指向测试库，并在每个用例后清空数据。
    monkeypatch.setattr(database, "engine", admin_engine)
    import src.repositories.runs as runs_repo
    import src.repositories.batches as batches_repo
    import src.repositories.handoff as handoff_repo
    import src.repositories.users as users_repo
    monkeypatch.setattr(runs_repo, "engine", admin_engine)
    monkeypatch.setattr(batches_repo, "engine", admin_engine)
    monkeypatch.setattr(handoff_repo, "engine", admin_engine)
    monkeypatch.setattr(users_repo, "engine", admin_engine)

    from src.models import metadata
    metadata.create_all(admin_engine)
    for table in (
        handoff_entries, handoff_packages, results, audits, runs, inputs, users,
    ):
        with admin_engine.begin() as conn:
            conn.execute(table.delete())
    yield admin_engine


@pytest.fixture()
def client(db):
    from src.main import app
    with TestClient(app) as test_client:
        yield test_client


def auth_headers(email: str) -> dict:
    return {"Authorization": f"Bearer {issue(email)}"}


@pytest.fixture()
def accounts(db):
    rows = [
        ("admin@demo.local", "admin"),
        ("operator@demo.local", "operator"),
        ("viewer@demo.local", "viewer"),
    ]
    with db.begin() as conn:
        for email, role in rows:
            conn.execute(users.insert().values(
                email=email, role=role, password_hash=hash_password("pw-2026"),
            ))
    return {role: email for email, role in rows}


# ---- 演练数据工厂 -------------------------------------------------------

def make_roster(relay: str = "WH-TEST") -> dict:
    return {
        "relay": relay,
        "minimum_observers": 1,
        "roster": [
            {"post": "东岸望台", "observer": "方群", "active": True},
            {"post": "潮沟转接", "observer": "陈箐", "active": True},
            {"post": "堤口备用", "observer": "陶松", "active": False},
        ],
        "withdrawal_posts": ["东岸望台", "潮沟转接"],
    }


def make_evidence(relay: str = "WH-TEST") -> dict:
    return {
        "relay": relay,
        "repeatable_read": {
            "first_attempts": [
                {"post": "东岸望台", "observed_active": 2, "isolation": "REPEATABLE READ", "decision": "committed"},
                {"post": "潮沟转接", "observed_active": 2, "isolation": "REPEATABLE READ", "decision": "insufficient_coverage"},
            ],
            "coverage_before_retry": {
                "active_posts": ["潮沟转接"], "active_observers": 1,
                "minimum_observers": 1, "shortfall": 0, "meets_floor": True,
            },
            "retry_decisions": [],
            "final_coverage": {
                "active_posts": ["潮沟转接"], "active_observers": 1,
                "minimum_observers": 1, "shortfall": 0, "meets_floor": True,
            },
        },
        "serializable": {
            "first_attempts": [
                {"post": "东岸望台", "observed_active": 2, "isolation": "SERIALIZABLE", "decision": "serialization_failure", "sqlstate": "40001"},
                {"post": "潮沟转接", "observed_active": 2, "isolation": "SERIALIZABLE", "decision": "insufficient_coverage"},
            ],
            "coverage_before_retry": {
                "active_posts": ["东岸望台", "潮沟转接"], "active_observers": 2,
                "minimum_observers": 1, "shortfall": 0, "meets_floor": True,
            },
            "retry_decisions": [
                {"post": "东岸望台", "observed_active": 2, "isolation": "SERIALIZABLE", "decision": "committed"},
            ],
            "final_coverage": {
                "active_posts": ["潮沟转接"], "active_observers": 1,
                "minimum_observers": 1, "shortfall": 0, "meets_floor": True,
            },
        },
        "dispatch_decision": "coverage_preserved",
    }


def insert_batch(db, payload: dict, owner="operator@demo.local") -> str:
    batch_id = new_id()
    with db.begin() as conn:
        conn.execute(inputs.insert().values(
            id=batch_id, label="批次", owner=owner, payload=payload,
            checksum=checksum(payload), is_demo=False, created_at_ms=now_ms(),
        ))
    return batch_id


def insert_run(
    db, batch_id: str, *, status="succeeded", with_evidence=True,
    with_completion_audit=True, corrupt_evidence_checksum=False,
    actor="operator@demo.local", finished_at=None,
) -> str:
    run_id = new_id()
    evidence = make_evidence()
    with db.begin() as conn:
        conn.execute(runs.insert().values(
            id=run_id, input_id=batch_id, actor=actor, status=status,
            created_at_ms=now_ms(),
            finished_at_ms=finished_at if finished_at is not None else now_ms(),
            attempts=1, claim=None, lease_at_ms=None, error=None,
        ))
        if with_evidence:
            stored = checksum(evidence)
            if corrupt_evidence_checksum:
                stored = "0" * 64
            conn.execute(results.insert().values(run_id=run_id, checksum=stored, evidence=evidence))
        if with_completion_audit and status == "succeeded":
            conn.execute(audits.insert().values(
                id=new_id(), actor=actor, action="run.finished", subject=run_id, created_at_ms=now_ms(),
            ))
    return run_id


def insert_succeeded_run(db, **kwargs) -> str:
    payload = make_roster(kwargs.pop("relay", "WH-TEST"))
    batch_id = insert_batch(db, payload)
    return insert_run(db, batch_id, **kwargs)
