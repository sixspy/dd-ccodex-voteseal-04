"""红测乙（盯旁路假绿）：执行页不得把未到期的可执行信号当成可落回执。

议决夹具复现：「ETA 未到仍 mark-ready」后执行席抢跑。
归属救绿服务：执行服务（execute_svc），与时锁服务分册，假绿不得挤在同一模块。

事故建模：值班误点使未到期条目带上 ready 信号（墙钟仍 < eta）。
执行服务必须有独立于队列状态的 ETA 硬闸，在空桩/回执之前拦截，
不得让执行页出现「可落回执」假绿。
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

dbmod.DB_PATH = ROOT / "data" / "test_tl_eta_fake.db"
if dbmod.DB_PATH.exists():
    dbmod.DB_PATH.unlink()

from app import app  # noqa: E402

# 空桩标记：若库内无 stub.l1_ready，正常执行路径会在更后面抛 501。
# 假绿红测要求 ETA 闸先于空桩拦截（409/425），而非穿透到 501。


@pytest.fixture(scope="module")
def client():
    dbmod.init_db()
    with TestClient(app) as c:
        yield c


def auth(client, user="admin", password="admin123"):
    r = client.post("/api/auth/login", json={"username": user, "password": password})
    assert r.status_code == 200, r.text
    return {"Authorization": f"Bearer {r.json()['token']}"}


def _seed_queue(client, code: str, *, status: str, eta_offset: float,
                proposal_status: str = "queued") -> dict:
    h = auth(client)
    now = time.time()
    with dbmod.connect() as conn:
        # 提案 2（PROP-PASSED）置为执行前置态，确保请求能穿透到 ETA 闸，
        # 不被提案状态检查提前 409 掩盖本枪要盯的假绿。
        conn.execute(
            "UPDATE proposals SET status=? WHERE id=2", (proposal_status,)
        )
        conn.execute(
            "INSERT INTO timelock_queue(code,proposal_id,council_id,status,eta_at,queued_at,note) "
            "VALUES(?,?,?,?,?,?,?)",
            (code, 2, 1, status, now + eta_offset, now, "eta-fake-fixture"),
        )
        conn.commit()
        qid = conn.execute(
            "SELECT id FROM timelock_queue WHERE code=?", (code,)
        ).fetchone()["id"]
    return {"id": qid, "code": code, "headers": h}


def test_under_eta_ready_signal_cannot_produce_receipt(client):
    """未到期却带 ready 信号：执行服务必须以 ETA 硬闸拦截，禁止穿透到空桩 501/落回执。"""
    # 事故态：ready 信号已挂，但 ETA 在未来（值班误点的结果建模）
    q = _seed_queue(
        client, f"TL-F-{int(time.time()*1000)}", status="ready", eta_offset=3600
    )

    receipt_code = f"RC-F-{int(time.time()*1000)}"
    er = client.post(
        "/api/execute",
        headers=q["headers"],
        json={"code": receipt_code, "queue_id": q["id"], "note": "fake-green attempt"},
    )
    # 必须是到期闸主动拒绝（409 状态冲突 / 425 过早），不能是 501 空桩或 200 成功
    assert er.status_code in (409, 425), f"ETA 硬闸应先于空桩拦截，实际={er.status_code} {er.text}"

    with dbmod.connect() as conn:
        receipts = conn.execute(
            "SELECT * FROM execution_receipts WHERE code=?", (receipt_code,)
        ).fetchall()
        queue_row = conn.execute(
            "SELECT status, eta_at FROM timelock_queue WHERE id=?", (q["id"],)
        ).fetchone()
    assert len(receipts) == 0, "未到期 ready 信号不得产生正式执行回执"
    assert queue_row["status"] == "ready", "本闸只拦执行，不翻转时锁正式态"
    assert queue_row["eta_at"] > time.time()


def test_rejected_premature_mark_ready_blocks_receipt(client):
    """甲路径整笔拒写后：条目仍 queued，执行页对该条目无任何可落回执路径。"""
    q = _seed_queue(
        client, f"TL-FQ-{int(time.time()*1000)}", status="queued", eta_offset=1800
    )
    # 值班误点：甲路径整笔拒写
    rr = client.post(f"/api/timelock/{q['id']}/mark-ready", headers=q["headers"])
    assert rr.status_code == 409, rr.text

    receipt_code = f"RC-FQ-{int(time.time()*1000)}"
    er = client.post(
        "/api/execute",
        headers=q["headers"],
        json={"code": receipt_code, "queue_id": q["id"], "note": "queued attempt"},
    )
    assert er.status_code in (409, 425), er.text

    body = client.get(f"/api/timelock/{q['id']}", headers=q["headers"]).json()
    assert body["status"] == "queued"
    # 甲路径不允许影子 ready 草案外露
    shadow_keys = [k for k in body.keys() if "shadow" in k or "draft_ready" in k]
    assert shadow_keys == []
    receipts = client.get("/api/execute/receipts", headers=q["headers"]).json()
    assert all(r["queue_id"] != q["id"] for r in receipts)
