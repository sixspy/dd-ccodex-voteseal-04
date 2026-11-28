"""红测丙（盯锁）：双会话并发抢「时锁到期互斥」写口，败方只留痕、禁止双成。

议决夹具复现：到期条目被两会话同时 mark-ready。
归属救绿服务：锁服务（locks），争用核销单独成段。
压测入口：race_tl_eta_ready。
"""
from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_tl_eta_race.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def auth(client, user="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _seed_due_queue(client, code: str) -> int:
    h = auth(client)
    now = time.time()
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, 2, 1, "queued", now - 5, now, "eta-race-fixture"),
        )
        conn.commit()
        return conn.execute(
            "SELECT id FROM timelock_queue WHERE code=?", (code,)
        ).fetchone()["id"]


def race_tl_eta_ready(client, queue_id: int) -> dict:
    """双会话压测入口：两个独立会话/线程同时抢同一到期条目的 mark-ready 写口。"""
    barrier = threading.Barrier(2)
    results: list[dict] = []

    def _session(username: str) -> dict:
        local = TestClient(app)
        h = auth(local, username, f"{username}123")
        barrier.wait()
        r = local.post(f"/api/timelock/{queue_id}/mark-ready", headers=h)
        return {"session": username, "status_code": r.status_code, "body": r.text}

    with ThreadPoolExecutor(max_workers=2) as pool:
        futs = [pool.submit(_session, "admin"), pool.submit(_session, "delegate")]
        results = [f.result() for f in futs]
    return {"results": results}


def test_dual_session_mark_ready_mutual_exclusion(client):
    """两路抢「时锁到期互斥」：恰一成功、一 409，败方只留痕，禁止无锁双成。"""
    qid = _seed_due_queue(client, f"TL-R-{int(time.time()*1000)}")

    outcome = race_tl_eta_ready(client, qid)
    codes = sorted(r["status_code"] for r in outcome["results"])
    assert codes == [200, 409], f"必须恰一胜一败，实际={codes}"

    with dbmod.connect() as conn:
        queue_row = conn.execute(
            "SELECT * FROM timelock_queue WHERE id=?", (qid,)
        ).fetchone()
        ready_audits = conn.execute(
            "SELECT * FROM audit_logs WHERE target=? AND action='timelock.ready'",
            (queue_row["code"],),
        ).fetchall()
        conflict_audits = conn.execute(
            "SELECT * FROM audit_logs WHERE target=? AND action='timelock.ready.conflict'",
            (queue_row["code"],),
        ).fetchall()
        leftovers = conn.execute(
            "SELECT * FROM resource_locks WHERE resource_key=?",
            (f"timelock-ready:{qid}",),
        ).fetchall()

    assert queue_row["status"] == "ready", "胜方落正式 ready"
    assert len(ready_audits) == 1, "正式 ready 审计只能有一条，禁止双成"
    assert len(conflict_audits) == 1, "败方必须且仅留一条冲突痕"
    assert len(leftovers) == 0, "争用核销后不得残留写口锁"


def test_loser_leaves_no_official_mutation(client):
    """败方会话只留痕：正式态与就绪时刻只反映胜方一笔。"""
    qid = _seed_due_queue(client, f"TL-RL-{int(time.time()*1000)}")
    race_tl_eta_ready(client, qid)

    with dbmod.connect() as conn:
        row = conn.execute(
            "SELECT status, ready_at, eta_at FROM timelock_queue WHERE id=?", (qid,)
        ).fetchone()
        receipts = conn.execute(
            "SELECT COUNT(*) c FROM execution_receipts WHERE queue_id=?", (qid,)
        ).fetchone()["c"]
    assert row["status"] == "ready"
    assert row["ready_at"] is not None and row["ready_at"] >= row["eta_at"]
    assert receipts == 0, "就绪闸本身不产生回执"
