"""时锁队列。"""
from __future__ import annotations

import time

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from auth import current_user, require_roles
from db import audit, connect, row_to_dict, rows_to_list
from locks import release, try_acquire
from policies import assert_proposal_status, assert_queue_status

router = APIRouter(prefix="/api/timelock", tags=["timelock"])


class QueueIn(BaseModel):
    code: str
    proposal_id: int
    note: str = ""


@router.get("")
def list_queue(user=Depends(current_user)):
    with connect() as conn:
        return rows_to_list(conn.execute("SELECT * FROM timelock_queue ORDER BY id DESC").fetchall())


@router.get("/{queue_id}")
def get_queue(queue_id: int, user=Depends(current_user)):
    with connect() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        if not row:
            raise HTTPException(404, "时锁条目不存在")
        return row_to_dict(row)


@router.post("/enqueue")
def enqueue(body: QueueIn, user=Depends(require_roles("admin", "delegate"))):
    key = f"timelock-enqueue:{body.proposal_id}"
    with connect() as conn:
        if not try_acquire(conn, key, user["username"], "enqueue"):
            raise HTTPException(409, "入队争用中")
        try:
            prop = conn.execute("SELECT * FROM proposals WHERE id=?", (body.proposal_id,)).fetchone()
            assert_proposal_status(prop, "passed")
            if conn.execute(
                "SELECT 1 FROM timelock_queue WHERE proposal_id=? AND status IN ('queued','ready')",
                (body.proposal_id,),
            ).fetchone():
                raise HTTPException(409, "提案已在时锁队列")
            if conn.execute("SELECT 1 FROM timelock_queue WHERE code=?", (body.code,)).fetchone():
                raise HTTPException(409, "时锁编号已存在")
            council = conn.execute(
                "SELECT * FROM councils WHERE id=?", (prop["council_id"],)
            ).fetchone()
            now = time.time()
            eta = now + council["timelock_secs"]
            cur = conn.execute(
                "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
                "VALUES(?,?,?,?,?,?,?)",
                (body.code, body.proposal_id, prop["council_id"], "queued", eta, now, body.note),
            )
            conn.execute("UPDATE proposals SET status='queued' WHERE id=?", (body.proposal_id,))
            audit(conn, user["username"], "timelock.enqueue", body.code, f"eta={eta}")
            conn.commit()
            qid = cur.lastrowid
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_queue(qid, user)


@router.post("/{queue_id}/mark-ready")
def mark_ready(queue_id: int, user=Depends(require_roles("admin", "delegate"))):
    """到期就绪闸（voteseal-04 甲路径）。

    - 时锁到期互斥：key=timelock-ready:{queue_id}，双会话抢锁恰一胜，败方只留痕。
    - 未到期整笔拒写：正式时锁仍 queued，另开 timelock.ready.reject 拒写痕。
    - 到期校验与就绪态同册同票：ETA 校验、status 翻转、ready_at、审计一次 commit。
    """
    key = f"timelock-ready:{queue_id}"
    with connect() as conn:
        head = conn.execute(
            "SELECT code FROM timelock_queue WHERE id=?", (queue_id,)
        ).fetchone()
        if not head:
            raise HTTPException(404, "时锁条目不存在")
        if not try_acquire(conn, key, user["username"], "timelock-ready"):
            holder = conn.execute(
                "SELECT holder FROM resource_locks WHERE resource_key=?", (key,)
            ).fetchone()
            audit(
                conn,
                user["username"],
                "timelock.ready.conflict",
                head["code"],
                f"争用落败，占用者={holder['holder'] if holder else '未知'}",
            )
            conn.commit()
            raise HTTPException(409, "时锁到期互斥争用中，本会话落败")
        try:
            row = conn.execute(
                "SELECT * FROM timelock_queue WHERE id=?", (queue_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "时锁条目不存在")
            if row["status"] != "queued":
                if row["status"] == "ready":
                    # 争用落败的第二种形态：锁未撞上，但他会话已抢先把条目升 ready
                    audit(
                        conn,
                        user["username"],
                        "timelock.ready.conflict",
                        row["code"],
                        "争用落败，他会话已抢先标为可执行",
                    )
                    conn.commit()
                    raise HTTPException(409, "时锁到期互斥争用中，本会话落败")
                raise HTTPException(
                    409,
                    f"时锁状态不允许：当前={row['status']} 允许=('queued',)",
                )
            now = time.time()
            if now < row["eta_at"]:
                # 提前就绪：整笔拒写，正式状态零改，仅落拒写痕
                audit(
                    conn,
                    user["username"],
                    "timelock.ready.reject",
                    row["code"],
                    f"ETA 未到拒写 eta={row['eta_at']} now={now}",
                )
                conn.commit()
                raise HTTPException(409, "时锁未到期，禁止标为可执行")
            # 同票：状态、就绪时刻、正式审计在同一事务落库
            conn.execute(
                "UPDATE timelock_queue SET status='ready', ready_at=? WHERE id=?",
                (now, queue_id),
            )
            audit(
                conn,
                user["username"],
                "timelock.ready",
                row["code"],
                f"到期可执行 eta={row['eta_at']} ready_at={now}",
            )
            conn.commit()
        finally:
            release(conn, key, user["username"])
            conn.commit()
        return get_queue(queue_id, user)


@router.post("/{queue_id}/cancel")
def cancel_queue(queue_id: int, user=Depends(require_roles("admin", "guardian"))):
    with connect() as conn:
        row = conn.execute("SELECT * FROM timelock_queue WHERE id=?", (queue_id,)).fetchone()
        assert_queue_status(row, "queued", "ready")
        conn.execute("UPDATE timelock_queue SET status='cancelled' WHERE id=?", (queue_id,))
        conn.execute(
            "UPDATE proposals SET status='cancelled' WHERE id=? AND status='queued'",
            (row["proposal_id"],),
        )
        audit(conn, user["username"], "timelock.cancel", row["code"], "取消时锁")
        conn.commit()
        return get_queue(queue_id, user)
