import threading

from sqlalchemy import create_engine, text
from sqlalchemy.engine import URL

from src.encoding import checksum, new_id, now_ms
from src.models import audits, handoff_entries, handoff_packages, results, runs

from conftest import auth_headers, insert_succeeded_run, make_evidence


def _fresh_engine():
    """新建独立连接池，模拟另一个服务实例/工作进程。"""
    url = URL.create(
        "postgresql+psycopg", username="scenario", password=None,
        host="localhost", database="handoff_test",
    )
    return create_engine(url)


def test_concurrent_forensics_and_completion_snapshot(client, db, accounts):
    """
    取证事务进行中，worker 并发把一场 queued 演练标记完成：
    该场被 FOR UPDATE 阻塞到取证事务结束，因此不进当前包，留到下次交班。
    """
    already_done = insert_succeeded_run(db)
    # 再造一场 queued 演练（无证据无完成审计），稍后由并发 worker 完成。
    from conftest import insert_batch, insert_run, make_roster
    batch_id = insert_batch(db, make_roster("WH-CONCURRENT"))
    concurrent_run = insert_run(
        db, batch_id, status="queued", with_evidence=False,
        with_completion_audit=False, finished_at=None,
    )

    barrier = threading.Event()
    worker_error = []

    def worker_finishes_run():
        # 等取证事务先打开并拿到 succeeded run 的行锁。
        barrier.wait(timeout=10)
        engine2 = _fresh_engine()
        try:
            evidence = make_evidence()
            with engine2.begin() as conn:
                # 对“发起取证时已完成”的 run 加 FOR UPDATE，会被取证事务阻塞到其提交。
                locked = conn.execute(
                    text("SELECT id FROM runs WHERE id = :rid FOR UPDATE"),
                    {"rid": already_done},
                ).scalar_one()
                assert locked == already_done
                # 取证事务提交后才走到这里：把另一场 queued 演练标记完成。
                conn.execute(runs.update().where(runs.c.id == concurrent_run).values(
                    status="succeeded", finished_at_ms=now_ms()))
                conn.execute(results.insert().values(
                    run_id=concurrent_run, checksum=checksum(evidence), evidence=evidence))
                conn.execute(audits.insert().values(
                    id=new_id(), actor="operator@demo.local", action="run.finished",
                    subject=concurrent_run, created_at_ms=now_ms()))
        except Exception as exc:  # pragma: no cover - 仅用于失败诊断
            worker_error.append(exc)
        finally:
            engine2.dispose()

    # 用仓储层直接驱动，便于在事务中段插入同步点。
    from src.repositories import handoff as handoff_repo

    original_select = handoff_repo._select_completed_runs

    def instrumented_select(connection):
        rows = original_select(connection)
        # 已取得快照与行锁，放行并发 worker（它将阻塞在同一 run 行上）。
        barrier.set()
        # 直接验证行锁互斥：独立连接带 lock_timeout 抢同一行，应立即超时。
        from sqlalchemy.exc import DBAPIError
        probe = _fresh_engine()
        try:
            with probe.connect() as pc:
                pc.execute(text("SET lock_timeout = 300"))
                blocked = pc.execute(
                    text("SELECT id FROM runs WHERE id = :rid FOR UPDATE"),
                    {"rid": already_done},
                ).scalar_one_or_none()
                raise AssertionError(f"行锁未互斥，意外读到 {blocked}")
        except DBAPIError as exc:
            assert getattr(exc.orig, "sqlstate", None) == "55P03", str(exc)
        finally:
            probe.dispose()
        # 再给 worker 时间发起并真正阻塞在锁上。
        threading.Event().wait(0.4)
        return rows

    handoff_repo._select_completed_runs = instrumented_select
    try:
        worker_thread = threading.Thread(target=worker_finishes_run)
        worker_thread.start()
        created = handoff_repo.create_package("并发取证", "operator@demo.local")
        worker_thread.join(timeout=15)
    finally:
        handoff_repo._select_completed_runs = original_select

    assert not worker_error, worker_error
    package = created["package"]
    # 当前包只含发起时已完成的那场。
    assert package["entry_count"] == 1
    with db.connect() as conn:
        packaged = {r[0] for r in conn.execute(
            text("SELECT run_id FROM handoff_entries WHERE package_id = :pid"),
            {"pid": package["id"]},
        )}
    assert packaged == {already_done}

    # 并发完成的那场留到下一次交班。
    second = handoff_repo.create_package("并发取证-次班", "operator@demo.local")["package"]
    assert second["entry_count"] == 1
    with db.connect() as conn:
        second_runs = {r[0] for r in conn.execute(
            text("SELECT run_id FROM handoff_entries WHERE package_id = :pid"),
            {"pid": second["id"]},
        )}
    assert second_runs == {concurrent_run}
    # 全场演练恰好各入一包，不重不漏。
    with db.connect() as conn:
        total_entries = conn.execute(text("SELECT count(*) FROM handoff_entries")).scalar_one()
        distinct_runs = conn.execute(text("SELECT count(DISTINCT run_id) FROM handoff_entries")).scalar_one()
    assert total_entries == 2 and distinct_runs == 2


def test_download_resume_after_simulated_restart(client, db, accounts, monkeypatch):
    """下载全程不依赖服务端会话：换一个全新引擎（模拟重启）仍可凭编号+offset 续领。"""
    for _ in range(4):
        insert_succeeded_run(db)
    created = client.post("/api/handoffs", json={"label": "重启续传"},
                          headers=auth_headers("operator@demo.local")).json()
    package = created["package"]
    monkeypatch.setattr("src.repositories.handoff.HANDOFF_PAGE_SIZE", 2)

    # 第一页用 API 领取。
    first = client.get(f"/api/handoffs/{package['id']}/entries",
                       params={"offset": 0, "limit": 2},
                       headers=auth_headers("viewer@demo.local")).json()
    assert [i["seq"] for i in first["items"]] == [1, 2]

    # 模拟服务重启：丢弃连接池，用全新引擎直接走仓储续领剩余页。
    restarted_engine = _fresh_engine()
    import src.repositories.handoff as handoff_repo
    original_engine = handoff_repo.engine
    handoff_repo.engine = restarted_engine
    try:
        page2 = handoff_repo.download_page(package["id"], 2, 2)
        page3 = handoff_repo.download_page(package["id"], page2["next_offset"], 2)
    finally:
        handoff_repo.engine = original_engine
        restarted_engine.dispose()

    assert [i["seq"] for i in page2["items"]] == [3, 4]
    assert page2["has_more"] is False
    assert page3["items"] == [] and page3["has_more"] is False
    # 凭包编号（而非内部 id）也能在重启后定位。
    got = client.get(f"/api/handoffs/{package['package_no']}",
                     headers=auth_headers("viewer@demo.local")).json()
    assert got["id"] == package["id"]


def test_concurrent_package_creation_never_duplicates_a_run(client, db, accounts):
    """两个取证同时发起：同一场演练只能进一个包，另一个收到 409 或空结果，绝不重复。"""
    from src.repositories.handoff import HandoffError, create_package
    for _ in range(3):
        insert_succeeded_run(db)

    start = threading.Barrier(2)
    outcomes = []

    def worker():
        start.wait()
        try:
            outcomes.append(("ok", create_package("并发建包", "operator@demo.local")))
        except HandoffError as exc:
            outcomes.append(("conflict", exc.status_code))

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=20)

    kinds = [kind for kind, _ in outcomes]
    # 至少一个成功；另一个要么冲突，要么因为已无候选而 409。
    assert "ok" in kinds, outcomes
    with db.connect() as conn:
        total_entries = conn.execute(text("SELECT count(*) FROM handoff_entries")).scalar_one()
        distinct_runs = conn.execute(text("SELECT count(DISTINCT run_id) FROM handoff_entries")).scalar_one()
    # 三场演练各出现一次：不漏不重。
    assert total_entries == 3 and distinct_runs == 3
    # 成功包的 entry_count 之和也只能是 3（被拦截的那个不计入）。
    packaged_counts = [
        payload["package"]["entry_count"]
        for kind, payload in outcomes if kind == "ok"
    ]
    assert sum(packaged_counts) == 3
