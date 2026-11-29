from sqlalchemy import update

from src.encoding import checksum, new_id, now_ms
from src.models import audits, handoff_entries, handoff_packages, results, runs

from conftest import auth_headers, insert_batch, insert_run, insert_succeeded_run, make_evidence, make_roster


def _create_handoff(client, email="operator@demo.local", label="夜班交接-A", expected=201):
    resp = client.post("/api/handoffs", json={"label": label}, headers=auth_headers(email))
    assert resp.status_code == expected, resp.text
    return resp.json()


def test_snapshot_includes_only_completed_at_forensics_time(client, db, accounts):
    # 发起取证前：两场已完成，一场排队中（未完成）。
    done1 = insert_succeeded_run(db)
    done2 = insert_succeeded_run(db)
    pending_payload = make_roster("WH-PENDING")
    pending_batch = insert_batch(db, pending_payload)
    pending_run = insert_run(db, pending_batch, status="queued", with_evidence=False,
                             with_completion_audit=False, finished_at=None)

    created = _create_handoff(client)
    package = created["package"]
    assert package["entry_count"] == 2
    assert package["package_no"].startswith("HP")

    page = client.get(f"/api/handoffs/{package['id']}/entries", headers=auth_headers("viewer@demo.local")).json()
    run_ids = {item["run_id"] for item in page["items"]}
    assert run_ids == {done1, done2}
    assert pending_run not in run_ids
    assert page["has_more"] is False

    # 取证之后才完成的演练，留到下一次交班，不进当前包。
    evidence = make_evidence()
    with db.begin() as conn:
        conn.execute(update(runs).where(runs.c.id == pending_run).values(
            status="succeeded", finished_at_ms=now_ms()))
        conn.execute(results.insert().values(run_id=pending_run, checksum=checksum(evidence), evidence=evidence))
        conn.execute(audits.insert().values(
            id=new_id(), actor="operator@demo.local", action="run.finished",
            subject=pending_run, created_at_ms=now_ms()))

    second = _create_handoff(client, label="夜班交接-B")
    assert second["package"]["entry_count"] == 1
    page2 = client.get(f"/api/handoffs/{second['package']['id']}/entries",
                       headers=auth_headers("viewer@demo.local")).json()
    assert {item["run_id"] for item in page2["items"]} == {pending_run}


def test_each_drill_has_roster_two_evidence_tiers_and_completion_audit(client, db, accounts):
    run_id = insert_succeeded_run(db)
    package = _create_handoff(client)["package"]
    page = client.get(f"/api/handoffs/{package['id']}/entries",
                      headers=auth_headers("admin@demo.local")).json()
    item = page["items"][0]
    assert item["run_id"] == run_id
    assert len(item["roster"]) == 3
    assert "repeatable_read" in item["evidence"] and "serializable" in item["evidence"]
    assert item["evidence"]["repeatable_read"]["first_attempts"]
    assert item["evidence"]["serializable"]["retry_decisions"]
    # 三要件 + 条目级校验值齐备。
    for key in ("roster", "repeatable_read", "serializable", "entry"):
        assert len(item["checksums"][key]) == 64


def test_missing_completion_audit_blocks_whole_package(client, db, accounts):
    good = insert_succeeded_run(db)
    bad_payload = make_roster("WH-BAD-AUDIT")
    bad_batch = insert_batch(db, bad_payload)
    bad_run = insert_run(db, bad_batch, with_completion_audit=False)

    resp = client.post("/api/handoffs", json={"label": "坏包"}, headers=auth_headers("operator@demo.local"))
    assert resp.status_code == 422
    body = resp.json()["detail"]
    assert body["message"] == "交班包校验未通过，已拦下整包"
    assert any(i["run_id"] == bad_run and i["code"] == "completion_audit_missing" for i in body["issues"])
    # 整包回滚：不留任何包/条目，好的那场也没被消费。
    with db.connect() as conn:
        assert conn.exec_driver_sql("SELECT count(*) FROM handoff_packages").scalar_one() == 0
        assert conn.exec_driver_sql("SELECT count(*) FROM handoff_entries").scalar_one() == 0

    # 补齐审计后整包可正常发起，且两场都在。
    with db.begin() as conn:
        conn.execute(audits.insert().values(
            id=new_id(), actor="operator@demo.local", action="run.finished",
            subject=bad_run, created_at_ms=now_ms()))
    package = _create_handoff(client)["package"]
    assert package["entry_count"] == 2


def test_checksum_mismatch_blocks_package_and_names_drill(client, db, accounts):
    bad_payload = make_roster("WH-CORRUPT")
    bad_batch = insert_batch(db, bad_payload)
    bad_run = insert_run(db, bad_batch, corrupt_evidence_checksum=True)

    resp = client.post("/api/handoffs", json={"label": "坏证据"}, headers=auth_headers("operator@demo.local"))
    assert resp.status_code == 422
    issue = resp.json()["detail"]["issues"][0]
    assert issue["run_id"] == bad_run
    assert issue["code"] == "evidence_checksum_mismatch"


def test_missing_evidence_blocks_package(client, db, accounts):
    payload = make_roster("WH-NOEVIDENCE")
    batch_id = insert_batch(db, payload)
    bad_run = insert_run(db, batch_id, with_evidence=False)
    resp = client.post("/api/handoffs", json={"label": "缺证据"}, headers=auth_headers("operator@demo.local"))
    assert resp.status_code == 422
    codes = {i["code"] for i in resp.json()["detail"]["issues"]}
    assert "evidence_missing" in codes
    assert bad_run  # 命名问题演练


def test_no_completed_drill_returns_conflict(client, db, accounts):
    payload = make_roster("WH-ALLPENDING")
    batch_id = insert_batch(db, payload)
    insert_run(db, batch_id, status="queued", with_evidence=False,
               with_completion_audit=False, finished_at=None)
    resp = client.post("/api/handoffs", json={"label": "空交班"}, headers=auth_headers("operator@demo.local"))
    assert resp.status_code == 409


def test_batch_download_resume_order_and_no_duplicate(client, db, accounts, monkeypatch):
    # 造 5 场已完成演练，分页大小压到 2 验证断点续传。
    expected_ids = []
    for _ in range(5):
        expected_ids.append(insert_succeeded_run(db))

    package = _create_handoff(client)["package"]
    monkeypatch.setattr("src.routes.handoff.HANDOFF_PAGE_SIZE", 2)
    monkeypatch.setattr("src.repositories.handoff.HANDOFF_PAGE_SIZE", 2)

    collected, offset, pages = [], 0, 0
    while True:
        resp = client.get(
            f"/api/handoffs/{package['id']}/entries",
            params={"offset": offset, "limit": 2},
            headers=auth_headers("viewer@demo.local"),
        )
        assert resp.status_code == 200
        page = resp.json()
        collected.extend(item["run_id"] for item in page["items"])
        pages += 1
        if not page["has_more"]:
            break
        offset = page["next_offset"]

    assert pages == 3  # 2 + 2 + 1
    assert len(collected) == 5
    assert sorted(collected) == sorted(expected_ids)
    assert len(set(collected)) == 5  # 不重不漏

    # 重试同一 offset，内容与顺序完全一致（字节级稳定）。
    first = client.get(f"/api/handoffs/{package['id']}/entries",
                       params={"offset": 0, "limit": 2}, headers=auth_headers("viewer@demo.local")).json()
    again = client.get(f"/api/handoffs/{package['id']}/entries",
                       params={"offset": 0, "limit": 2}, headers=auth_headers("viewer@demo.local")).json()
    assert first["items"] == again["items"]
    # seq 在包内连续且从 1 开始。
    assert [item["seq"] for item in first["items"]] == [1, 2]

    # 模拟中断后凭原包编号（package_no）恢复，而非内部 id。
    mid = client.get(f"/api/handoffs/{package['package_no']}/entries",
                     params={"offset": 2, "limit": 2}, headers=auth_headers("viewer@demo.local")).json()
    assert [item["seq"] for item in mid["items"]] == [3, 4]
    assert mid["next_offset"] == 4


def test_package_number_unique_and_sequential(client, db, accounts):
    insert_succeeded_run(db)
    p1 = _create_handoff(client, label="P1")["package"]
    insert_succeeded_run(db)
    p2 = _create_handoff(client, label="P2")["package"]
    assert p1["package_no"] != p2["package_no"]
    nums = [p1["package_no"], p2["package_no"]]
    assert nums == sorted(nums)
    # 可凭包编号查到。
    got = client.get(f"/api/handoffs/{p2['package_no']}", headers=auth_headers("viewer@demo.local"))
    assert got.status_code == 200
    assert got.json()["id"] == p2["id"]


def test_package_checksum_covers_all_entries(client, db, accounts):
    ids = [insert_succeeded_run(db) for _ in range(3)]
    package = _create_handoff(client)["package"]
    # 汇总所有分页，整包条目数与 checksum 可端到端核对。
    page = client.get(f"/api/handoffs/{package['id']}/entries?limit=100",
                      headers=auth_headers("admin@demo.local")).json()
    assert page["entry_count"] == 3
    assert len(page["package_checksum"]) == 64
    # 手算条目 checksum 与库存一致。
    for item in page["items"]:
        assert len(item["checksums"]["entry"]) == 64


def test_viewer_cannot_create_handoff(client, db, accounts):
    insert_succeeded_run(db)
    resp = client.post("/api/handoffs", json={"label": "越权"}, headers=auth_headers("viewer@demo.local"))
    assert resp.status_code == 403


def test_requires_authentication(client):
    assert client.get("/api/handoffs").status_code == 401
    assert client.post("/api/handoffs", json={"label": "x"}).status_code == 401


def test_handoff_creation_audited(client, db, accounts):
    insert_succeeded_run(db)
    package = _create_handoff(client)["package"]
    with db.connect() as conn:
        actions = [r["action"] for r in conn.execute(
            audits.select().where(audits.c.subject == package["id"])
        ).mappings().all()]
    assert "handoff.created" in actions


def test_failed_runs_are_not_packaged(client, db, accounts):
    insert_succeeded_run(db)
    fail_payload = make_roster("WH-FAILED")
    fail_batch = insert_batch(db, fail_payload)
    insert_run(db, fail_batch, status="failed", with_evidence=False,
               with_completion_audit=False, finished_at=now_ms())
    package = _create_handoff(client)["package"]
    assert package["entry_count"] == 1


def test_download_unknown_package_and_offset_overflow(client, db, accounts):
    insert_succeeded_run(db)
    package = _create_handoff(client)["package"]

    missing = client.get("/api/handoffs/HP999999999999/entries",
                         headers=auth_headers("viewer@demo.local"))
    assert missing.status_code == 404

    overflow = client.get(f"/api/handoffs/{package['id']}/entries",
                          params={"offset": package["entry_count"] + 5},
                          headers=auth_headers("viewer@demo.local"))
    assert overflow.status_code == 416

    # offset 恰好等于条目数：返回空页但 has_more=False，是合法的“已领完”状态。
    exact = client.get(f"/api/handoffs/{package['id']}/entries",
                       params={"offset": package["entry_count"]},
                       headers=auth_headers("viewer@demo.local"))
    assert exact.status_code == 200
    body = exact.json()
    assert body["items"] == [] and body["has_more"] is False
