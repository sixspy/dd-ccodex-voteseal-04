"""红测甲（盯写口）：ETA 未到 mark-ready 必须整笔拒写，正式时锁仍 queued。

议决夹具复现：「ETA 未到仍 mark-ready」。
归属救绿服务：时锁服务（timelock_svc）。
"""
from __future__ import annotations

import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
os.environ.setdefault("PYTHONPATH", str(ROOT / "backend"))

import db as dbmod  # noqa: E402

dbmod.DB_PATH = ROOT / "data" / "test_tl_eta_write.db"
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


def seed_queue(client, code: str, *, eta_offset: float) -> dict:
    """直插一条受控 ETA 的 queued 时锁条目（提案 2 = PROP-PASSED）。"""
    h = auth(client)
    now = time.time()
    with dbmod.connect() as conn:
        conn.execute(
            "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, 2, 1, "queued", now + eta_offset, now, "eta-write-fixture"),
        )
        conn.commit()
        qid = conn.execute(
            "SELECT id FROM timelock_queue WHERE code=?", (code,)
        ).fetchone()["id"]
    return {"id": qid, "code": code, "headers": h}


def get_row(client, qid: int, h: dict) -> dict:
    r = client.get(f"/api/timelock/{qid}", headers=h)
    assert r.status_code == 200, r.text
    return r.json()


def test_eta_not_reached_mark_ready_is_rejected(client):
    """未到期点就绪：409 整笔拒写，正式态零改。"""
    q = seed_queue(client, f"TL-W-{int(time.time()*1000)}", eta_offset=3600)
    before = get_row(client, q["id"], q["headers"])

    r = client.post(f"/api/timelock/{q['id']}/mark-ready", headers=q["headers"])
    assert r.status_code == 409, r.text

    after = get_row(client, q["id"], q["headers"])
    # 正式时锁零改：仍 queued，ETA 不被挪动，无就绪时刻
    assert after["status"] == "queued"
    assert after["eta_at"] == before["eta_at"]
    assert after.get("ready_at") is None


def test_premature_ready_leaves_reject_audit_trace_only(client):
    """提前就绪须另开拒写痕：只许审计留 timelock.ready.reject，正式态零改。"""
    q = seed_queue(client, f"TL-WR-{int(time.time()*1000)}", eta_offset=7200)

    r = client.post(f"/api/timelock/{q['id']}/mark-ready", headers=q["headers"])
    assert r.status_code == 409, r.text

    with dbmod.connect() as conn:
        reject_rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action='timelock.ready.reject' AND target=?",
            (q["code"],),
        ).fetchall()
        ready_rows = conn.execute(
            "SELECT * FROM audit_logs WHERE action='timelock.ready' AND target=?",
            (q["code"],),
        ).fetchall()
        queue_row = conn.execute(
            "SELECT * FROM timelock_queue WHERE id=?", (q["id"],)
        ).fetchone()
    assert len(reject_rows) == 1, "未到期拒写必须且仅落一条拒写痕"
    assert len(ready_rows) == 0, "拒写不得产生正式 ready 审计"
    assert queue_row["status"] == "queued"


def test_ready_only_after_eta_with_same_ticket_audit(client):
    """到期后才可标 ready；ETA 与状态写入同票落库并跨表联查账实。"""
    q = seed_queue(client, f"TL-WO-{int(time.time()*1000)}", eta_offset=-10)

    r = client.post(f"/api/timelock/{q['id']}/mark-ready", headers=q["headers"])
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "ready"
    assert body.get("ready_at") is not None
    assert body["ready_at"] >= body["eta_at"]

    # 跨表联查：ready 正式行必带同票 ready 审计痕，双戳齐全、账实一致
    with dbmod.connect() as conn:
        joined = conn.execute(
            "SELECT q.code, q.status, q.eta_at, q.ready_at, a.action AS audit_action, "
            "a.created_at AS audit_at "
            "FROM timelock_queue q JOIN audit_logs a ON a.target=q.code "
            "WHERE q.id=? AND a.action='timelock.ready'",
            (q["id"],),
        ).fetchall()
    assert len(joined) == 1, "ready 行必须与同票审计痕一一对应"
    row = joined[0]
    assert row["status"] == "ready"
    assert row["ready_at"] is not None and row["ready_at"] >= row["eta_at"]
    assert row["audit_at"] >= row["eta_at"]


def test_ready_ledger_and_audit_filter_cross_table(client):
    """历史账实联查册与审计筛选：拒写痕/就绪痕可按 action 核，账实一致。"""
    q = seed_queue(client, f"TL-WL-{int(time.time()*1000)}", eta_offset=3600)
    client.post(f"/api/timelock/{q['id']}/mark-ready", headers=q["headers"])

    # 审计服务按 action+target 核拒写痕
    r = client.get(
        "/api/audit",
        headers=q["headers"],
        params={"action": "timelock.ready.reject", "target": q["code"]},
    )
    assert r.status_code == 200, r.text
    assert len(r.json()) == 1

    # 历史服务跨表账实册：该 queued 条目带 1 条拒写痕、0 条就绪痕且账实一致
    ledger = client.get("/api/history/timelock-ready-ledger", headers=q["headers"]).json()
    item = next(x for x in ledger if x["code"] == q["code"])
    assert item["status"] == "queued"
    assert item["reject_traces"] == 1
    assert item["ready_traces"] == 0
    assert item["account_consistent"] is True
