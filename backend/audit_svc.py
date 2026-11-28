"""审计查询。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from auth import current_user
from db import connect, rows_to_list

router = APIRouter(prefix="/api/audit", tags=["audit"])


@router.get("")
def list_audit(
    limit: int = 100,
    action: str | None = None,
    target: str | None = None,
    user=Depends(current_user),
):
    limit = max(1, min(limit, 500))
    where, params = [], []
    if action:
        where.append("action=?")
        params.append(action)
    if target:
        where.append("target=?")
        params.append(target)
    clause = (" WHERE " + " AND ".join(where)) if where else ""
    with connect() as conn:
        return rows_to_list(
            conn.execute(
                f"SELECT * FROM audit_logs{clause} ORDER BY id DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
        )
