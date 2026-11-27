"""卷空间分步回收 / 旧卷一次性整理 / 维护态排空与故障恢复测试。"""

from __future__ import annotations

import sqlite3
import threading
import time

import pytest

from app import create_app
from app.db import init_schema
from app.space import _classify_sqlite_error


@pytest.fixture()
def app(tmp_path):
    application = create_app(db_path=tmp_path / "drill.db")
    application.config.update(TESTING=True, DRAIN_TIMEOUT=2.0)
    yield application


@pytest.fixture()
def client(app):
    return app.test_client()


def make_free_pages(db_path, rows: int = 600, blob: int = 4000) -> int:
    """在已为 INCREMENTAL 模式的库上制造大量 freelist 空闲页。"""
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 2
        conn.execute("CREATE TABLE IF NOT EXISTS bulk_filler(id INTEGER PRIMARY KEY, body TEXT)")
        conn.executemany(
            "INSERT INTO bulk_filler(body) VALUES(?)",
            [("x" * blob,)] * rows,
        )
        conn.commit()
        conn.execute("DROP TABLE bulk_filler")  # 与 reset 一样 DROP，页进 freelist
        conn.commit()
        return conn.execute("PRAGMA freelist_count").fetchone()[0]
    finally:
        conn.close()


# ---------------------------------------------------------------------------
# 状态度量 / 全新库模式
# ---------------------------------------------------------------------------

def test_fresh_db_is_incremental_and_reports_space(client):
    resp = client.get("/api/space")
    assert resp.status_code == 200
    space = resp.get_json()["space"]
    assert space["auto_vacuum"] == 2
    assert space["incremental_ready"] is True
    assert space["needs_reorganize"] is False
    assert space["page_size"] == 4096
    assert space["file_bytes"] > 0
    assert "freelist_count" in space

    state = client.get("/api/state").get_json()["state"]
    assert state["space"]["incremental_ready"] is True
    assert state["maintenance"]["mode"] == "normal"


def test_home_renders_space_panel_for_fresh_db(client):
    html = client.get("/").get_data(as_text=True)
    assert "SQLite 卷空间" in html
    assert 'name="max_pages"' in html
    assert "/space/reclaim" in html


# ---------------------------------------------------------------------------
# 页数上限校验 + 零空闲
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("bad", ["abc", "0", "-5", "", "1000001"])
def test_reclaim_rejects_bad_cap(client, bad):
    resp = client.post("/api/space/reclaim", json={"max_pages": bad})
    assert resp.status_code == 400
    assert resp.get_json()["error"]["code"] == "bad_pages"


def test_reclaim_zero_free_reports_zero_shrink(client):
    resp = client.post("/api/space/reclaim", json={"max_pages": 50})
    assert resp.status_code == 200
    result = resp.get_json()["result"]
    assert result["nothing_to_reclaim"] is True
    assert result["pages_reclaimed"] == 0
    assert result["bytes_shrunk"] == 0

    ops = client.get("/api/space").get_json()["ops"]
    assert ops[0]["status"] == "done" and ops[0]["kind"] == "reclaim"


# ---------------------------------------------------------------------------
# 分步回收：严格以执行时空闲页为准、不超过上限、报告真实字节
# ---------------------------------------------------------------------------

def test_stepwise_capped_reclaim_uses_freelist_and_reports_bytes(app, client):
    db_path = app.config["DB_PATH"]
    free = make_free_pages(db_path, rows=700)
    assert free > 100

    # 第一步：上限 50 -> 恰好减少 50 个 freelist 页（执行时为准），文件确实缩小。
    r1 = client.post("/api/space/reclaim", json={"max_pages": 50})
    assert r1.status_code == 200, r1.get_json()
    s1 = r1.get_json()["result"]
    assert s1["max_pages"] == 50
    assert s1["freelist_before"] >= 50
    assert s1["pages_requested"] == 50
    assert s1["pages_reclaimed"] == 50
    assert s1["freelist_after"] == s1["freelist_before"] - 50
    assert s1["bytes_before"] > s1["bytes_after"]
    assert s1["bytes_shrunk"] == s1["bytes_before"] - s1["bytes_after"]
    # 物理截断页数 >= freelist 减少页数（trunk 整理可能多截断零头页）。
    assert s1["bytes_shrunk"] >= s1["pages_reclaimed"] * s1["page_size"]

    # 第二步：再来 50，freelist 继续下降，累计文件进一步缩小。
    r2 = client.post("/api/space/reclaim", json={"max_pages": 50})
    s2 = r2.get_json()["result"]
    assert s2["pages_reclaimed"] == 50
    assert s2["freelist_before"] == s1["freelist_after"]
    assert s2["bytes_before"] <= s1["bytes_after"] + s1["page_size"]
    assert s2["bytes_shrunk"] > 0

    # 上限大于空闲页：以空闲页为准全部收完，之后再回收是 0。
    r3 = client.post("/api/space/reclaim", json={"max_pages": 999999})
    s3 = r3.get_json()["result"]
    assert s3["pages_reclaimed"] == s3["freelist_before"]
    assert s3["freelist_after"] == 0

    r4 = client.post("/api/space/reclaim", json={"max_pages": 100})
    s4 = r4.get_json()["result"]
    assert s4["nothing_to_reclaim"] is True and s4["bytes_shrunk"] == 0


def test_normal_handover_and_plan_work_between_reclaim_steps(app, client):
    make_free_pages(app.config["DB_PATH"], rows=300)

    assert client.post("/api/space/reclaim", json={"max_pages": 30}).status_code == 200

    # 两步之间照常交接。
    handover = client.post("/api/handover", json={
        "pod_uid": "10000000-0000-4000-8000-000000000001",
        "target_rs_id": "rs-v2",
    })
    assert handover.status_code == 200, handover.get_json()

    # 交接后旧组旧计划会被退回，但按当前状态重新生成的计划可执行。
    plan = client.post("/api/plans", json={"rs_id": "rs-v1"}).get_json()["result"]
    executed = client.post(f"/api/plans/{plan['plan_id']}/execute")
    assert executed.status_code == 200, executed.get_json()

    # 再走一步回收，仍然正常。
    again = client.post("/api/space/reclaim", json={"max_pages": 30})
    assert again.status_code == 200

    state = client.get("/api/state").get_json()["state"]
    pod = next(p for p in state["pods"]
               if p["uid"] == "10000000-0000-4000-8000-000000000001")
    assert pod["rs_id"] == "rs-v2"


# ---------------------------------------------------------------------------
# 旧 NONE 卷：提示并确认后一次性整理
# ---------------------------------------------------------------------------

def make_old_none_volume(path) -> None:
    """造一个 auto_vacuum=NONE 且缺少 space_ops 表的“旧卷”。"""
    conn = sqlite3.connect(path)
    try:
        conn.execute("PRAGMA auto_vacuum = NONE")
        init_schema(conn)  # 当前 schema 全建出来
        conn.execute("DROP TABLE IF EXISTS space_ops")  # 旧版本没有这张表
        conn.commit()
        conn.executemany(
            "INSERT INTO audit_log(ok, kind, message) VALUES (1, 'old_churn', ?)",
            [("y" * 500,) for _ in range(200)],
        )
        conn.commit()
        conn.execute("DELETE FROM audit_log")
        conn.commit()
        assert conn.execute("PRAGMA auto_vacuum").fetchone()[0] == 0
    finally:
        conn.close()


def test_old_none_volume_prompts_and_requires_confirm_then_reorg(app, client, tmp_path):
    # 用一个独立旧卷路径替换 app：先造旧卷，再针对它 create_app。
    old_db = tmp_path / "old-volume.db"
    make_old_none_volume(old_db)
    old_app = create_app(old_db)
    old_app.config.update(TESTING=True)
    c = old_app.test_client()

    space = c.get("/api/space").get_json()["space"]
    assert space["auto_vacuum"] == 0
    assert space["needs_reorganize"] is True

    html = c.get("/").get_data(as_text=True)
    assert "需要先做“一次性整理”" in html
    assert 'name="confirm" value="1"' in html
    assert 'name="max_pages"' not in html

    # NONE 模式分步回收被明确引导去整理。
    blocked = c.post("/api/space/reclaim", json={"max_pages": 50})
    assert blocked.status_code == 409
    assert blocked.get_json()["error"]["code"] == "reorganize_required"

    # 不确认 / 假确认都不行。
    assert c.post("/api/space/reorganize", json={}).status_code == 400
    assert c.post("/api/space/reorganize", json={"confirm": False}).status_code == 400

    # 表单不勾 confirm 也被后端拒绝。
    form_bad = c.post("/space/reorganize", data={}, follow_redirects=True)
    assert "必须由值班员" in form_bad.get_data(as_text=True)

    done = c.post("/api/space/reorganize", json={"confirm": True})
    assert done.status_code == 200, done.get_json()
    result = done.get_json()["result"]
    assert result["auto_vacuum_before"] == 0
    assert result["auto_vacuum_after"] == 2

    after = c.get("/api/space").get_json()["space"]
    assert after["incremental_ready"] is True
    assert after["needs_reorganize"] is False

    # 旧卷里已提交的数据（这里是迁移后播种的样例）可查可用。
    state = c.get("/api/state").get_json()["state"]
    assert len(state["replicasets"]) == 2 and len(state["pods"]) == 5
    assert c.post("/api/handover", json={
        "pod_uid": "10000000-0000-4000-8000-000000000001",
        "target_rs_id": "rs-v2",
    }).status_code == 200

    # 整理后分步回收可用（此时可能 0 空闲，也算成功）。
    assert c.post("/api/space/reclaim", json={"max_pages": 10}).status_code == 200


# ---------------------------------------------------------------------------
# 重启恢复：遗留 running 改判 interrupted，回收可重试
# ---------------------------------------------------------------------------

def test_restart_marks_running_op_interrupted_and_retry_succeeds(tmp_path):
    db_path = tmp_path / "restart.db"
    app1 = create_app(db_path)
    # 模拟进程被 kill -9 前留下的 running 记录。
    with sqlite3.connect(db_path) as conn:
        conn.execute(
            "INSERT INTO space_ops(kind, status, max_pages) VALUES ('reclaim','running', 77)"
        )
        conn.commit()
    del app1

    app2 = create_app(db_path)  # 重启引导
    c = app2.test_client()
    ops = c.get("/api/space").get_json()["ops"]
    row = next(o for o in ops if o["max_pages"] == 77)
    assert row["status"] == "interrupted"
    assert "重启" in row["error_message"] or row["error_code"] == "interrupted_restart"

    # 回收可重试并成功。
    resp = c.post("/api/space/reclaim", json={"max_pages": 10})
    assert resp.status_code == 200
    latest = c.get("/api/space").get_json()["ops"][0]
    assert latest["status"] == "done"


# ---------------------------------------------------------------------------
# 维护态闸门：新写入 503、查询放行、排空在途写入
# ---------------------------------------------------------------------------

def test_maintenance_mode_rejects_writes_but_allows_reads(app, client):
    gate = app.extensions["maintenance_gate"]
    gate.begin_maintenance("测试维护中")
    try:
        api = client.post("/api/handover", json={
            "pod_uid": "10000000-0000-4000-8000-000000000001",
            "target_rs_id": "rs-v2",
        })
        assert api.status_code == 503
        body = api.get_json()
        assert body["error"]["code"] == "maintenance_in_progress"
        assert body["error"]["retryable"] is True
        assert api.headers.get("Retry-After")

        # 查询不受闸门限制。
        assert client.get("/api/state").status_code == 200
        assert client.get("/").status_code == 200

        # 普通表单写入被 flash + 重定向回空间面板。
        form = client.post("/handover", data={
            "pod_uid": "x", "target_rs_id": "rs-v2",
        })
        assert form.status_code == 302
        assert form.headers["Location"].endswith("#space-panel")
    finally:
        gate.end_maintenance()

    # 维护结束后写入恢复（合法交接 -> 200）。
    ok = client.post("/api/handover", json={
        "pod_uid": "10000000-0000-4000-8000-000000000001",
        "target_rs_id": "rs-v2",
    })
    assert ok.status_code == 200


def test_second_concurrent_reorganize_is_rejected(app):
    from app.maintenance import MaintenanceAlreadyActive

    gate = app.extensions["maintenance_gate"]
    gate.begin_maintenance("first")
    try:
        with pytest.raises(MaintenanceAlreadyActive):
            gate.begin_maintenance("second", drain_timeout=0.1)
    finally:
        gate.end_maintenance()


def test_drain_times_out_and_restores_gate(app):
    from app.space import reorganize_space
    from app.services import UseCaseError

    gate = app.extensions["maintenance_gate"]
    assert gate.enter_writer() is True  # 模拟一个一直没结束的在途写入
    try:
        conn = sqlite3.connect(app.config["DB_PATH"])
        try:
            with pytest.raises(UseCaseError) as exc:
                reorganize_space(
                    conn, app.config["DB_PATH"], True,
                    gate=gate, drain_timeout=0.3,
                )
            assert exc.value.code == "drain_timeout"
            assert exc.value.status == 503
        finally:
            conn.close()
        assert gate.mode == "normal"
        # 闸门已恢复：新写入可以登记（这里会把计数再加一，随后配对释放）。
        assert gate.enter_writer() is True
        gate.leave_writer()
    finally:
        gate.leave_writer()


def test_drain_waits_for_accepted_writer_then_reorg_http_200(app, client):
    gate = app.extensions["maintenance_gate"]
    assert gate.enter_writer() is True  # 已受理、仍在执行的写入

    result: dict = {}

    def worker():
        c = app.test_client()
        resp = c.post("/api/space/reorganize", json={"confirm": True})
        result["status"] = resp.status_code
        result["body"] = resp.get_json()

    t = threading.Thread(target=worker, daemon=True)
    t.start()

    # 等整理请求进入维护态（它会等待我们手里的在途写入）。
    deadline = time.time() + 3
    while time.time() < deadline and not gate.is_maintenance():
        time.sleep(0.02)
    assert gate.is_maintenance()

    # 维护态期间，新的写入立刻被退回 503。
    blocked = client.post("/api/plans", json={"rs_id": "rs-v1"})
    assert blocked.status_code == 503
    assert blocked.get_json()["error"]["code"] == "maintenance_in_progress"
    # 查询仍然 200。
    assert client.get("/api/space").status_code == 200

    # “已受理的写入结束” -> 放行排空，整理继续并成功。
    gate.leave_writer()
    t.join(timeout=10)
    assert not t.is_alive()
    assert result.get("status") == 200, result.get("body")
    assert gate.mode == "normal"


# ---------------------------------------------------------------------------
# 空间不足 / IO 故障：落 failed、可重试
# ---------------------------------------------------------------------------

def test_insufficient_space_is_507_and_retry_marks_done(app, client, monkeypatch):
    from app import space as space_mod

    make_free_pages(app.config["DB_PATH"], rows=200)

    def boom(vac, pages):  # noqa: ANN001
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(space_mod, "_run_incremental_vacuum", boom)
    resp = client.post("/api/space/reclaim", json={"max_pages": 20})
    assert resp.status_code == 507
    err = resp.get_json()["error"]
    assert err["code"] == "insufficient_space"
    assert err["retryable"] is True

    ops = client.get("/api/space").get_json()["ops"]
    assert ops[0]["status"] == "failed"
    assert ops[0]["error_code"] == "insufficient_space"

    # 排除空间问题后（撤销故障注入），相同操作可重试成功。
    monkeypatch.undo()
    ok = client.post("/api/space/reclaim", json={"max_pages": 20})
    assert ok.status_code == 200, ok.get_json()
    latest = client.get("/api/space").get_json()["ops"][0]
    assert latest["status"] == "done"


def test_error_classification():
    full = sqlite3.OperationalError("database or disk is full")
    code, status = _classify_sqlite_error(full)
    # Python 3.11 可能带 SQLITE_FULL 扩展码，也可能只靠文案；两种都应识别。
    assert status in (507, 503)
    if "full" in str(full):
        assert code in ("insufficient_space", "space_op_failed")

    io_err = sqlite3.OperationalError("disk I/O error")
    code2, status2 = _classify_sqlite_error(io_err)
    assert code2 == "space_op_failed" and status2 == 503
