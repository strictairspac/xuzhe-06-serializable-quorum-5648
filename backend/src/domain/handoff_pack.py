"""交班包领域装配：把一场已完成演练拆成班表、两档证据、完成审计三件套并校验。"""

from dataclasses import dataclass, field

from src.constants import Action
from src.encoding import checksum
from src.models import audits, inputs, results, runs


class IssueCode:
    RUN_NOT_SUCCEEDED = "run_not_succeeded"
    EVIDENCE_MISSING = "evidence_missing"
    EVIDENCE_CHECKSUM_MISMATCH = "evidence_checksum_mismatch"
    INPUT_MISSING = "input_missing"
    INPUT_CHECKSUM_MISMATCH = "input_checksum_mismatch"
    ROSTER_MISSING = "roster_missing"
    COMPLETION_AUDIT_MISSING = "completion_audit_missing"


@dataclass(frozen=True)
class DrillIssue:
    run_id: str
    code: str
    detail: str


@dataclass(frozen=True)
class DrillEntry:
    run_id: str
    finished_at_ms: int | None
    roster: list
    repeatable_evidence: dict
    serializable_evidence: dict
    dispatch_decision: str
    roster_checksum: str
    repeatable_checksum: str
    serializable_checksum: str
    entry_checksum: str
    issues: list[DrillIssue] = field(default_factory=tuple)

    def as_payload(self, seq: int) -> dict:
        return {
            "seq": seq,
            "run_id": self.run_id,
            "finished_at_ms": self.finished_at_ms,
            "dispatch_decision": self.dispatch_decision,
            "roster": self.roster,
            "evidence": {
                "repeatable_read": self.repeatable_evidence,
                "serializable": self.serializable_evidence,
            },
            "checksums": {
                "roster": self.roster_checksum,
                "repeatable_read": self.repeatable_checksum,
                "serializable": self.serializable_checksum,
                "entry": self.entry_checksum,
            },
        }


def _verify_evidence(run_row, evidence_row) -> tuple[dict | None, str | None, list[DrillIssue]]:
    issues: list[DrillIssue] = []
    run_id = run_row["id"]
    if evidence_row is None:
        issues.append(DrillIssue(run_id, IssueCode.EVIDENCE_MISSING, "缺少运行证据表 run_evidence 记录"))
        return None, None, issues
    stored = evidence_row["checksum"]
    actual = checksum(evidence_row["evidence"])
    if stored != actual:
        issues.append(DrillIssue(
            run_id, IssueCode.EVIDENCE_CHECKSUM_MISMATCH,
            f"证据总校验值不符：库存 {stored}，重算 {actual}",
        ))
    return evidence_row["evidence"], stored, issues


def assemble_entry(connection, run_row) -> DrillEntry:
    """装配单场演练；任何缺件/校验失败都记进 issues，由调用方决定是否整包拦截。"""
    run_id = run_row["id"]
    issues: list[DrillIssue] = []

    if run_row["status"] != "succeeded":
        issues.append(DrillIssue(run_id, IssueCode.RUN_NOT_SUCCEEDED, f"演练状态为 {run_row['status']}，未完成"))

    evidence_row = connection.execute(
        results.select().where(results.c.run_id == run_id)
    ).mappings().first()
    evidence, evidence_stored_checksum, evidence_issues = _verify_evidence(run_row, evidence_row)
    issues.extend(evidence_issues)

    input_row = connection.execute(
        inputs.select().where(inputs.c.id == run_row["input_id"])
    ).mappings().first()
    roster = []
    roster_checksum = ""
    if input_row is None:
        issues.append(DrillIssue(run_id, IssueCode.INPUT_MISSING, f"缺少输入批次 {run_row['input_id']}"))
    else:
        stored_input_checksum = input_row["checksum"]
        actual_input_checksum = checksum(input_row["payload"])
        if stored_input_checksum != actual_input_checksum:
            issues.append(DrillIssue(
                run_id, IssueCode.INPUT_CHECKSUM_MISMATCH,
                f"输入批次校验值不符：库存 {stored_input_checksum}，重算 {actual_input_checksum}",
            ))
        roster = input_row["payload"].get("roster")
        if not roster:
            issues.append(DrillIssue(run_id, IssueCode.ROSTER_MISSING, "班表 roster 缺失或为空"))
        else:
            roster_checksum = checksum(roster)

    completion_audit = connection.execute(
        audits.select().where(
            audits.c.subject == run_id, audits.c.action == Action.COMPLETE
        ).limit(1)
    ).first()
    if completion_audit is None:
        issues.append(DrillIssue(run_id, IssueCode.COMPLETION_AUDIT_MISSING, "缺少完成审计 run.finished 事件"))

    repeatable_evidence = {}
    serializable_evidence = {}
    dispatch_decision = ""
    repeatable_checksum = ""
    serializable_checksum = ""
    if evidence:
        repeatable_evidence = evidence.get("repeatable_read", {})
        serializable_evidence = evidence.get("serializable", {})
        dispatch_decision = evidence.get("dispatch_decision", "")
        repeatable_checksum = checksum(repeatable_evidence)
        serializable_checksum = checksum(serializable_evidence)

    # 条目校验值只覆盖稳定业务内容，不含自身 checksum，避免自引用。
    entry_body = {
        "run_id": run_id,
        "input_id": run_row["input_id"],
        "roster": roster,
        "repeatable_read": repeatable_evidence,
        "serializable": serializable_evidence,
        "dispatch_decision": dispatch_decision,
    }
    entry_checksum = checksum(entry_body)

    return DrillEntry(
        run_id=run_id,
        finished_at_ms=run_row["finished_at_ms"],
        roster=roster,
        repeatable_evidence=repeatable_evidence,
        serializable_evidence=serializable_evidence,
        dispatch_decision=dispatch_decision,
        roster_checksum=roster_checksum,
        repeatable_checksum=repeatable_checksum,
        serializable_checksum=serializable_checksum,
        entry_checksum=entry_checksum,
        issues=tuple(issues),
    )


def package_checksum(package_id: str, entries: list[DrillEntry]) -> str:
    """整包校验值，覆盖包编号与全部条目（按固定顺序），保证重试字节级一致。"""
    return checksum({
        "package_id": package_id,
        "entries": [
            {
                "run_id": entry.run_id,
                "entry_checksum": entry.entry_checksum,
                "roster_checksum": entry.roster_checksum,
                "repeatable_checksum": entry.repeatable_checksum,
                "serializable_checksum": entry.serializable_checksum,
            }
            for entry in entries
        ],
    })
