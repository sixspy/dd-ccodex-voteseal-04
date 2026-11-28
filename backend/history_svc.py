"""历史检索。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/history", tags=["history"])


@router.get("/timeline")
def timeline(limit: int = 50, user=Depends(current_user)):
    limit = max(1, min(limit, 200))
    with connect() as conn:
        audits = rows_to_list(
            conn.execute(
                "SELECT code, actor, action, target, detail, created_at, 'audit' AS kind "
                "FROM audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        receipts = rows_to_list(
            conn.execute(
                "SELECT code, executed_by AS actor, 'execute' AS action, "
                "printf('proposal:%s', proposal_id) AS target, tx_digest AS detail, created_at, "
                "'receipt' AS kind FROM execution_receipts ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        vetoes = rows_to_list(
            conn.execute(
                "SELECT code, guardian AS actor, 'veto' AS action, "
                "printf('proposal:%s', proposal_id) AS target, reason AS detail, created_at, "
                "'veto' AS kind FROM veto_records ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        )
        merged = audits + receipts + vetoes
        merged.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
        return merged[:limit]


@router.get("/timelock-ready-ledger")
def timelock_ready_ledger(user=Depends(current_user)):
    """就绪闸账实：时锁册与审计册跨表联查，ETA/就绪双戳与同票痕对账。"""
    with connect() as conn:
        rows = conn.execute(
            "SELECT q.id, q.code, q.status, q.eta_at, q.queued_at, q.ready_at, "
            "SUM(CASE WHEN a.action='timelock.ready' THEN 1 ELSE 0 END) AS ready_traces, "
            "SUM(CASE WHEN a.action='timelock.ready.reject' THEN 1 ELSE 0 END) AS reject_traces, "
            "SUM(CASE WHEN a.action='timelock.ready.conflict' THEN 1 ELSE 0 END) AS conflict_traces "
            "FROM timelock_queue q LEFT JOIN audit_logs a ON a.target=q.code "
            "GROUP BY q.id ORDER BY q.id DESC"
        ).fetchall()
        ledger = []
        for r in rows:
            item = dict(r)
            # 账实规则：正式 ready 必有且仅有一条同票 ready 痕；未到期不得为 ready
            item["account_consistent"] = (
                (r["status"] != "ready" or r["ready_traces"] == 1)
                and (
                    r["status"] != "ready"
                    or (r["ready_at"] is not None and r["ready_at"] >= r["eta_at"])
                )
            )
            ledger.append(item)
        return ledger
