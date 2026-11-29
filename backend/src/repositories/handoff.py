"""交班包存取：发起取证的冻结快照、包编号、条目持久化与断点续传读取。"""

from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError

from src.constants import (
    Action, HANDOFF_PAGE_SIZE, PACKAGE_NO_PREFIX, PACKAGE_NO_WIDTH, Status,
)
from src.database import engine
from src.domain.handoff_pack import DrillEntry, assemble_entry, package_checksum
from src.encoding import checksum, new_id, now_ms
from src.models import handoff_entries, handoff_packages, runs
from src.repositories.audit import record

# 包编号分配的咨询锁键（固定常量，仅在本事务内持有，提交即释放）。
_PACKAGE_NO_LOCK_KEY = 0x48414E44  # "HAND"


class HandoffError(Exception):
    """交班包业务拒绝（无候选、校验拦截等）。"""

    def __init__(self, status_code: int, message: str, details=None):
        super().__init__(message)
        self.status_code = status_code
        self.message = message
        self.details = details or []


class PackageIntegrityError(HandoffError):
    def __init__(self, details):
        super().__init__(422, "交班包校验未通过，已拦下整包", details)


def _next_package_no(connection) -> str:
    """基于计数生成固定宽度包编号；咨询锁串行化分配，避免并发重号。"""
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _PACKAGE_NO_LOCK_KEY})
    total = connection.execute(select(func.count()).select_from(handoff_packages)).scalar_one()
    return f"{PACKAGE_NO_PREFIX}{total + 1:0{PACKAGE_NO_WIDTH}d}"


def _select_completed_runs(connection):
    """
    冻结快照：在同一事务里锁定所有已完成且尚未入包的 run。
    FOR UPDATE 锁住这些行，并发 worker 对同批 run 的状态变更会阻塞到本事务结束，
    因而本次发起取证后才完成的演练不会被纳入（其在快照读取时尚非 succeeded 或已被锁等待）。
    排序固定，保证包内顺序确定。
    """
    packaged = select(handoff_entries.c.run_id)
    query = (
        select(runs)
        .where(runs.c.status == Status.SUCCEEDED, runs.c.id.not_in(packaged))
        .order_by(runs.c.finished_at_ms.asc(), runs.c.id.asc())
        .with_for_update(skip_locked=False)
    )
    return [dict(row) for row in connection.execute(query).mappings()]


def create_package(label: str, owner: str) -> dict:
    try:
        return _create_package(label, owner)
    except IntegrityError as error:
        # 并发取证兜底：run_id 唯一约束或包编号冲突时，整事务已回滚，转成干净的 409。
        raise HandoffError(409, "交班包并发冲突，该批演练可能已被另一个取证包收录，请重试") from error


def _create_package(label: str, owner: str) -> dict:
    package_id = new_id()
    with engine.begin() as connection:
        cutoff = now_ms()
        run_rows = _select_completed_runs(connection)
        if not run_rows:
            raise HandoffError(409, "当前没有已完成且未交班的演练，无法发起取证")

        entries: list[DrillEntry] = [assemble_entry(connection, row) for row in run_rows]
        issues = [
            {"run_id": entry.run_id, "code": issue.code, "detail": issue.detail}
            for entry in entries for issue in entry.issues
        ]
        if issues:
            raise PackageIntegrityError(issues)

        package_no = _next_package_no(connection)
        total_checksum = package_checksum(package_id, entries)
        package_row = {
            "id": package_id,
            "package_no": package_no,
            "label": label,
            "owner": owner,
            "cutoff_ms": cutoff,
            "entry_count": len(entries),
            "checksum": total_checksum,
            "created_at_ms": now_ms(),
        }
        connection.execute(handoff_packages.insert().values(**package_row))

        created = now_ms()
        for seq, entry in enumerate(entries, start=1):
            connection.execute(handoff_entries.insert().values(
                id=new_id(),
                package_id=package_id,
                run_id=entry.run_id,
                seq=seq,
                roster_checksum=entry.roster_checksum,
                repeatable_checksum=entry.repeatable_checksum,
                serializable_checksum=entry.serializable_checksum,
                checksum=entry.entry_checksum,
                created_at_ms=created,
            ))
        record(connection, owner, Action.HANDOFF, package_id)

    return {"package": _read_package(package_id)}


def _read_package(package_id: str) -> dict | None:
    with engine.connect() as connection:
        row = connection.execute(
            handoff_packages.select().where(handoff_packages.c.id == package_id)
        ).mappings().first()
        return dict(row) if row else None


def _read_by_no(package_no: str) -> dict | None:
    with engine.connect() as connection:
        row = connection.execute(
            handoff_packages.select().where(handoff_packages.c.package_no == package_no)
        ).mappings().first()
        return dict(row) if row else None


def find_package(package_id_or_no: str) -> dict | None:
    if package_id_or_no.startswith(PACKAGE_NO_PREFIX):
        package = _read_by_no(package_id_or_no)
        if package:
            return package
    return _read_package(package_id_or_no)


def list_packages(limit: int, offset: int):
    query = select(handoff_packages).order_by(
        handoff_packages.c.created_at_ms.desc(), handoff_packages.c.id.desc()
    )
    with engine.connect() as connection:
        return [dict(row) for row in connection.execute(query.limit(limit).offset(offset)).mappings()]


def _entry_join_query():
    from src.models import inputs, results
    return (
        select(
            handoff_entries.c.seq,
            handoff_entries.c.run_id,
            handoff_entries.c.checksum.label("stored_entry_checksum"),
            handoff_entries.c.roster_checksum,
            handoff_entries.c.repeatable_checksum,
            handoff_entries.c.serializable_checksum,
            runs.c.input_id,
            runs.c.finished_at_ms,
            runs.c.status,
            inputs.c.payload,
            results.c.evidence,
        )
        .select_from(
            handoff_entries
            .join(runs, handoff_entries.c.run_id == runs.c.id)
            .join(inputs, runs.c.input_id == inputs.c.id)
            .join(results, results.c.run_id == runs.c.id)
        )
    )


def _materialize(row) -> dict:
    """把联表行还原为条目，并在读取路径再次核对三要件校验值。"""
    evidence = row["evidence"] or {}
    roster = (row["payload"] or {}).get("roster", [])
    repeatable = evidence.get("repeatable_read", {})
    serializable = evidence.get("serializable", {})

    actual_roster = checksum(roster)
    actual_repeatable = checksum(repeatable)
    actual_serializable = checksum(serializable)
    actual_entry = checksum({
        "run_id": row["run_id"],
        "input_id": row["input_id"],
        "roster": roster,
        "repeatable_read": repeatable,
        "serializable": serializable,
        "dispatch_decision": evidence.get("dispatch_decision", ""),
    })
    mismatches = []
    if actual_roster != row["roster_checksum"]:
        mismatches.append("roster")
    if actual_repeatable != row["repeatable_checksum"]:
        mismatches.append("repeatable_read")
    if actual_serializable != row["serializable_checksum"]:
        mismatches.append("serializable")
    if actual_entry != row["stored_entry_checksum"]:
        mismatches.append("entry")

    return {
        "seq": row["seq"],
        "run_id": row["run_id"],
        "finished_at_ms": row["finished_at_ms"],
        "dispatch_decision": evidence.get("dispatch_decision", ""),
        "roster": roster,
        "evidence": {"repeatable_read": repeatable, "serializable": serializable},
        "checksums": {
            "roster": row["roster_checksum"],
            "repeatable_read": row["repeatable_checksum"],
            "serializable": row["serializable_checksum"],
            "entry": row["stored_entry_checksum"],
        },
        "checksum_mismatches": mismatches,
    }


def download_page(package_id: str, offset: int, limit: int = HANDOFF_PAGE_SIZE, actor: str | None = None):
    """
    定序定长分页，纯 offset 游标：重试同一 offset 永远得到同样的条目与顺序。
    服务重启不影响（无内存会话）；客户端凭包编号 + next_offset 恢复。
    """
    package = _read_package(package_id)
    if package is None:
        raise HandoffError(404, "交班包不存在")
    if offset > package["entry_count"]:
        raise HandoffError(416, f"偏移越界：包内共 {package['entry_count']} 场，offset={offset}")

    query = _entry_join_query().where(
        handoff_entries.c.package_id == package_id
    ).order_by(handoff_entries.c.seq.asc())
    with engine.begin() as connection:
        rows = connection.execute(query.limit(limit).offset(offset)).mappings().all()
        items = [_materialize(row) for row in rows]
        corrupted = [
            {
                "run_id": item["run_id"],
                "code": "stored_checksum_mismatch",
                "detail": f"读取校验失败字段：{','.join(item['checksum_mismatches'])}",
            }
            for item in items if item["checksum_mismatches"]
        ]
        if corrupted:
            raise PackageIntegrityError(corrupted)
        for item in items:
            item.pop("checksum_mismatches", None)
        returned = len(items)
        next_offset = offset + returned
        page = {
            "package_id": package_id,
            "package_no": package["package_no"],
            "offset": offset,
            "limit": limit,
            "entry_count": package["entry_count"],
            "next_offset": next_offset,
            "has_more": next_offset < package["entry_count"],
            "package_checksum": package["checksum"],
            "items": items,
        }
        if actor and not page["has_more"] and returned:
            record(connection, actor, Action.DOWNLOAD, package_id)
        return page
