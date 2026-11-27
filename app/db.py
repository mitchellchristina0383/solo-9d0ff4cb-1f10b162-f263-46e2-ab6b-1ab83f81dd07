"""SQLite 连接、建表与样例数据。"""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from typing import Any

SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS replicasets (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    selector_json TEXT NOT NULL,
    desired       INTEGER NOT NULL CHECK (desired >= 0),
    drill         INTEGER NOT NULL DEFAULT 0,
    note          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS pods (
    uid         TEXT PRIMARY KEY,          -- 交接前后 UID 不变
    name        TEXT NOT NULL UNIQUE,
    labels_json TEXT NOT NULL,
    ready       INTEGER NOT NULL,          -- 就绪状态，交接时保留
    rs_id       TEXT NOT NULL REFERENCES replicasets(id) ON DELETE RESTRICT,
    created_at  TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS services (
    id            TEXT PRIMARY KEY,
    name          TEXT NOT NULL UNIQUE,
    selector_json TEXT NOT NULL,
    note          TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS handovers (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    pod_uid          TEXT NOT NULL,
    pod_name         TEXT NOT NULL,
    from_rs_id       TEXT,
    from_rs_name     TEXT NOT NULL DEFAULT '',
    to_rs_id         TEXT,
    to_rs_name       TEXT NOT NULL DEFAULT '',
    old_labels_json  TEXT NOT NULL DEFAULT '{}',
    new_labels_json  TEXT NOT NULL DEFAULT '{}',
    desired_change   TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS plans (
    id               INTEGER PRIMARY KEY AUTOINCREMENT,
    rs_id            TEXT NOT NULL REFERENCES replicasets(id) ON DELETE CASCADE,
    status           TEXT NOT NULL DEFAULT 'pending', -- pending | executed | returned
    basis_desired    INTEGER NOT NULL,
    basis_uids_json  TEXT NOT NULL DEFAULT '[]',
    add_count        INTEGER NOT NULL DEFAULT 0,
    delete_uids_json TEXT NOT NULL DEFAULT '[]',
    summary          TEXT NOT NULL DEFAULT '',
    stale_reason     TEXT NOT NULL DEFAULT '',
    result           TEXT NOT NULL DEFAULT '',
    created_at       TEXT NOT NULL DEFAULT (datetime('now')),
    executed_at      TEXT
);

CREATE TABLE IF NOT EXISTS audit_log (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    ok         INTEGER NOT NULL DEFAULT 1,
    kind       TEXT NOT NULL,
    message    TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- 空间回收操作记录：一次性整理（VACUUM 转 incremental 模式）与每一步分步回收。
-- status=running 的行在进程被 kill / 重启后由启动引导统一改判为 interrupted，
-- 用来说明“上一次操作可能中途断过”，但不影响已提交的演练数据，操作可重试。
CREATE TABLE IF NOT EXISTS space_ops (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    kind               TEXT NOT NULL,             -- reorganize | reclaim
    status             TEXT NOT NULL DEFAULT 'running',
                         -- running | done | failed | interrupted
    max_pages          INTEGER,                   -- 值班员输入的页数上限
    freelist_before    INTEGER,
    freelist_after     INTEGER,
    pages_reclaimed    INTEGER NOT NULL DEFAULT 0, -- 空闲页实际减少量（<= max_pages）
    page_size          INTEGER,
    bytes_before       INTEGER,                   -- 主库文件执行前字节数
    bytes_after        INTEGER,                   -- 主库文件执行后字节数
    bytes_shrunk       INTEGER NOT NULL DEFAULT 0, -- os.path.getsize 实测缩小字节
    truncated_pages    INTEGER NOT NULL DEFAULT 0, -- bytes_shrunk / page_size
    auto_vacuum_before INTEGER,
    auto_vacuum_after  INTEGER,
    pid                INTEGER,
    error_code         TEXT NOT NULL DEFAULT '',
    error_message      TEXT NOT NULL DEFAULT '',
    created_at         TEXT NOT NULL DEFAULT (datetime('now')),
    finished_at        TEXT
);
"""

# --- 固定 ID，方便测试与演练脚本引用 ---------------------------------------

RS_OLD = "rs-v1"
RS_NEW = "rs-v2"
SVC_SHOP = "svc-shop"

UID_V1_READY_1 = "10000000-0000-4000-8000-000000000001"
UID_V1_READY_2 = "10000000-0000-4000-8000-000000000002"
UID_V1_NOTREADY_3 = "10000000-0000-4000-8000-000000000003"
UID_V2_READY_1 = "20000000-0000-4000-8000-000000000004"
UID_V2_READY_2 = "20000000-0000-4000-8000-000000000005"

CONFLICT_APP_RS = "rs-conflict-app"
CONFLICT_OVERLAP_RS = "rs-conflict-overlap"


def connect(db_path: str | Path) -> sqlite3.Connection:
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=15.0)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    # 整理（VACUUM）期间查询会等待锁，而不是立刻报 database is locked。
    db.execute("PRAGMA busy_timeout = 15000")
    return db


def connect_autocommit(db_path: str | Path) -> sqlite3.Connection:
    """空间整理/回收专用连接：isolation_level=None 走原生 autocommit。

    - ``PRAGMA auto_vacuum`` / ``VACUUM`` 不能处在 Python sqlite3 的隐式事务里；
    - 分步回收必须用 ``executescript`` 才能让 ``PRAGMA incremental_vacuum(N)``
      一次性走完（CPython 的 ``execute()`` 对该 pragma 每次只推进一页，已在
      Python 3.11 / SQLite 3.40 实测确认，见 docs/SPACE_DELIVERY.md）。
    """
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(path), timeout=30.0, isolation_level=None)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout = 30000")
    return db


def database_is_fresh(db_path: str | Path) -> bool:
    """物理库文件是否尚不存在或为空（用于决定能否直接出生即 incremental 模式）。"""
    path = Path(db_path)
    return (not path.exists()) or path.stat().st_size == 0


def bootstrap_database(db_path: str | Path) -> sqlite3.Connection:
    """应用启动引导。

    全新空库：在建表前设置 ``PRAGMA auto_vacuum=INCREMENTAL``，出生即支持分步回收，
    不需要一次性 VACUUM。
    已有卷（典型为旧版本留下的 auto_vacuum=NONE 库）：**绝不** 自动改这个模式，
    只做 ``CREATE TABLE IF NOT EXISTS`` 迁移与空库播种；是否做一次性整理由值班员
    在首页确认后触发。
    """
    is_fresh = database_is_fresh(db_path)
    db = connect(db_path)
    if is_fresh:
        db.execute("PRAGMA auto_vacuum = INCREMENTAL")
    init_schema(db)
    seed_if_empty(db)
    return db


def init_schema(db: sqlite3.Connection) -> None:
    db.executescript(SCHEMA)
    db.commit()


def _seed_data(db: sqlite3.Connection) -> None:
    """写入固定样例。

    web-v1 故意设成期望 4 / 现有归属 3，使“生成增容计划”一步即可看到动作；
    交接 1 个就绪 Pod 后变成期望 3 / 归属 2，旧计划依据失效，必须重算。
    """
    replicasets = [
        (
            RS_OLD,
            "web-v1",
            {"app": "shop", "release": "blue"},
            4,
            0,
            "旧 ReplicaSet（蓝组），值班员要把正在接流量的 Pod 移交给新控制器",
        ),
        (
            RS_NEW,
            "web-v2",
            {"app": "shop", "release": "green"},
            2,
            0,
            "新 ReplicaSet（绿组），交接目标",
        ),
    ]
    db.executemany(
        "INSERT INTO replicasets(id, name, selector_json, desired, drill, note)"
        " VALUES (?,?,?,?,?,?)",
        [(rid, name, json.dumps(sel, ensure_ascii=False), desired, drill, note)
         for rid, name, sel, desired, drill, note in replicasets],
    )

    pods = [
        ("web-v1-a1", UID_V1_READY_1,
         {"app": "shop", "release": "blue", "zone": "a"}, 1, RS_OLD),
        ("web-v1-b2", UID_V1_READY_2,
         {"app": "shop", "release": "blue", "zone": "b"}, 1, RS_OLD),
        ("web-v1-c3", UID_V1_NOTREADY_3,
         {"app": "shop", "release": "blue", "zone": "a"}, 0, RS_OLD),
        ("web-v2-d4", UID_V2_READY_1,
         {"app": "shop", "release": "green", "zone": "b"}, 1, RS_NEW),
        ("web-v2-e5", UID_V2_READY_2,
         {"app": "shop", "release": "green", "zone": "a"}, 1, RS_NEW),
    ]
    db.executemany(
        "INSERT INTO pods(name, uid, labels_json, ready, rs_id) VALUES (?,?,?,?,?)",
        [(name, uid, json.dumps(labels, ensure_ascii=False), ready, rs_id)
         for name, uid, labels, ready, rs_id in pods],
    )

    db.execute(
        "INSERT INTO services(id, name, selector_json, note) VALUES (?,?,?,?)",
        (
            SVC_SHOP,
            "shop-svc",
            json.dumps({"app": "shop"}, ensure_ascii=False),
            "原 Service：只用等值标签 app=shop 选择 Pod，就绪 Pod 才进入 endpoints 名单",
        ),
    )

    db.execute(
        "INSERT INTO audit_log(ok, kind, message) VALUES (1, 'seed', ?)",
        ("已载入初始样例：2 个 ReplicaSet、5 个 Pod（4 个就绪）、1 个 Service",),
    )
    db.commit()


def seed_if_empty(db: sqlite3.Connection) -> bool:
    count = db.execute("SELECT COUNT(*) AS c FROM replicasets").fetchone()["c"]
    if count:
        return False
    _seed_data(db)
    return True


def reset_to_seed(db: sqlite3.Connection) -> None:
    """清空全部演练数据并恢复初始样例（供页面“重置”和测试使用）。

    注意：这里刻意**不**执行 VACUUM，也不改变 auto_vacuum 模式。
    DROP 掉的表页会进入 freelist，于是“重置多次后文件不缩小、有空闲页”的
    场景正好留给值班员用分步回收处理。旧 NONE 卷重置后仍是 NONE，仍会提示
    先做一次性整理。
    """
    db.executescript(
        """
        DROP TABLE IF EXISTS space_ops;
        DROP TABLE IF EXISTS audit_log;
        DROP TABLE IF EXISTS plans;
        DROP TABLE IF EXISTS handovers;
        DROP TABLE IF EXISTS services;
        DROP TABLE IF EXISTS pods;
        DROP TABLE IF EXISTS replicasets;
        """
    )
    init_schema(db)
    _seed_data(db)
