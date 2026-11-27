"""SQLite 卷空间：状态度量、分步回收（incremental_vacuum）、一次性整理（VACUUM）。

关键事实（Python 3.11 / SQLite 3.40 实测，详见 docs/SPACE_DELIVERY.md）：

- 旧卷默认 ``auto_vacuum=0(NONE)``，删除/重置只产生 freelist 空闲页，文件不缩小；
  ``PRAGMA incremental_vacuum`` 在 NONE 模式下是空操作。
- 全新库在建表前执行 ``PRAGMA auto_vacuum=INCREMENTAL`` 即出生为模式 2。
- 已有 NONE 卷必须 ``PRAGMA auto_vacuum=INCREMENTAL; VACUUM;`` 才完成转换，
  VACUUM 还会一次性重建并缩小主库，需要约一个主库大小的额外卷/日志空间。
- 分步回收的页数以执行瞬间 ``PRAGMA freelist_count`` 为准，取
  ``pages = min(值班员上限, freelist_count)``，再执行
  ``PRAGMA incremental_vacuum(pages)``。
- CPython 的 ``cursor.execute("PRAGMA incremental_vacuum(N)")`` 对该 pragma
  每次只推进一页（驱动 step 行为），**必须用** ``executescript`` 才能让 N 生效。
- “主库实际缩小多少字节”不能用 pages*page_size 推算：freelist trunk 整理会让
  文件截断页数与 freelist 减少量有零头差异；因此一律用执行前后
  ``os.path.getsize`` 的实测差值上报。
- VACUUM / incremental_vacuum 被 kill -9 或遇 ENOSPC 后，SQLite 回滚恢复，
  已提交数据 ``integrity_check=ok``，空间操作可重试（已实测）。
"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Any

from .db import connect, connect_autocommit
from .maintenance import DrainTimeout, MaintenanceAlreadyActive, MaintenanceGate
from .services import UseCaseError

MAINTENANCE_MESSAGE = (
    "正在对 SQLite 主库做一次性整理（VACUUM），新的写入已临时暂停，"
    "请几十秒后重试；查询/刷新不受影响（如遇锁等待请稍后刷新）。"
)

AUTO_VACUUM_LABELS = {
    0: "NONE（普通旧卷：需先一次性整理才能分步回收）",
    1: "FULL（删除即自动回收）",
    2: "INCREMENTAL（支持按页分步回收）",
}

MAX_PAGES_LIMIT = 1_000_000


# ---------------------------------------------------------------------------
# 度量
# ---------------------------------------------------------------------------

def human_bytes(num: int | float | None) -> str:
    try:
        n = float(num or 0)
    except (TypeError, ValueError):
        n = 0.0
    sign = "-" if n < 0 else ""
    n = abs(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            if unit == "B":
                return f"{sign}{int(n)} {unit}"
            return f"{sign}{n:.1f} {unit}"
        n /= 1024
    return f"{sign}{n:.1f} TB"


def _pragma_int(db: sqlite3.Connection, name: str) -> int:
    row = db.execute(f"PRAGMA {name}").fetchone()
    return int(row[0]) if row is not None else 0


def collect_space_info(db_path: str | Path, db: sqlite3.Connection | None = None) -> dict[str, Any]:
    """汇总主库文件与 PRAGMA 指标。可传入请求级连接，也可自行短连接。"""
    path = Path(db_path)
    file_bytes = path.stat().st_size if path.exists() else 0
    allocated_bytes = file_bytes
    try:
        st = path.stat()
        if hasattr(st, "st_blocks"):
            allocated_bytes = int(st.st_blocks) * 512
    except OSError:
        pass

    own_conn = db is None
    if own_conn:
        db = connect(path)
    try:
        page_size = _pragma_int(db, "page_size") or 4096
        page_count = _pragma_int(db, "page_count")
        freelist_count = _pragma_int(db, "freelist_count")
        auto_vacuum = _pragma_int(db, "auto_vacuum")
    finally:
        if own_conn and db is not None:
            db.close()

    return {
        "db_path": str(path),
        "file_exists": path.exists(),
        "file_bytes": file_bytes,
        "file_bytes_human": human_bytes(file_bytes),
        "allocated_bytes_on_disk": allocated_bytes,
        "allocated_bytes_human": human_bytes(allocated_bytes),
        "page_size": page_size,
        "page_count": page_count,
        "freelist_count": freelist_count,
        "reclaimable_bytes_estimate": freelist_count * page_size,
        "reclaimable_human": human_bytes(freelist_count * page_size),
        "auto_vacuum": auto_vacuum,
        "auto_vacuum_label": AUTO_VACUUM_LABELS.get(auto_vacuum, f"未知模式 {auto_vacuum}"),
        "incremental_ready": auto_vacuum == 2,
        "needs_reorganize": auto_vacuum != 2,
    }


def recent_ops(db: sqlite3.Connection, limit: int = 8) -> list[dict[str, Any]]:
    rows = db.execute(
        "SELECT * FROM space_ops ORDER BY id DESC LIMIT ?", (int(limit),)
    ).fetchall()
    ops = [dict(r) for r in rows]
    for op in ops:
        op["kind_cn"] = {"reorganize": "一次性整理", "reclaim": "分步回收"}.get(
            op.get("kind"), op.get("kind")
        )
        op["status_cn"] = {
            "running": "进行中",
            "done": "完成",
            "failed": "失败·可重试",
            "interrupted": "中断·重启恢复·可重试",
        }.get(op.get("status"), op.get("status"))
        op["bytes_shrunk_human"] = human_bytes(op.get("bytes_shrunk"))
        op["bytes_before_human"] = human_bytes(op.get("bytes_before"))
        op["bytes_after_human"] = human_bytes(op.get("bytes_after"))
    return ops


def recover_interrupted_ops(db: sqlite3.Connection) -> int:
    """启动引导：上个进程遗留的 running 记录一律改判 interrupted。

    单 worker 部署下，新进程启动时不可能还有旧 VACUUM 在跑。被 kill -9 时
    没来得及写终态的行留在这里，给值班员明确的“上次中断、可重试”提示。
    """
    cur = db.execute(
        """
        UPDATE space_ops
           SET status = 'interrupted',
               finished_at = datetime('now'),
               error_code = 'interrupted_restart',
               error_message = CASE
                   WHEN error_message = '' THEN '进程/容器在操作结束前退出；重启后已提交演练数据完好，操作可重试。'
                   ELSE error_message
               END
         WHERE status = 'running'
        """
    )
    db.commit()
    return int(cur.rowcount or 0)


def last_reorganize_state(db: sqlite3.Connection) -> dict[str, Any] | None:
    row = db.execute(
        "SELECT * FROM space_ops WHERE kind = 'reorganize' ORDER BY id DESC LIMIT 1"
    ).fetchone()
    if row is None:
        return None
    item = dict(row)
    item["status_cn"] = {
        "running": "进行中",
        "done": "完成",
        "failed": "失败·可重试",
        "interrupted": "中断·重启恢复·可重试",
    }.get(item.get("status"), item.get("status"))
    return item


# ---------------------------------------------------------------------------
# 操作记录（best-effort，空间不足时写终态本身也可能失败）
# ---------------------------------------------------------------------------

def _create_op(db: sqlite3.Connection, **fields: Any) -> int:
    cols = ["kind", "status", "pid"]
    vals: list[Any] = [fields.get("kind"), fields.get("status", "running"), os.getpid()]
    for key in (
        "max_pages", "freelist_before", "freelist_after", "pages_reclaimed",
        "page_size", "bytes_before", "bytes_after", "bytes_shrunk",
        "truncated_pages", "auto_vacuum_before", "auto_vacuum_after",
        "error_code", "error_message",
    ):
        if key in fields:
            cols.append(key)
            vals.append(fields[key])
    placeholders = ",".join("?" for _ in cols)
    cur = db.execute(
        f"INSERT INTO space_ops ({','.join(cols)}) VALUES ({placeholders})", vals
    )
    return int(cur.lastrowid)


def _finish_op(db: sqlite3.Connection, op_id: int, **fields: Any) -> None:
    if not fields:
        return
    assignments = ", ".join(f"{k} = ?" for k in fields)
    vals = list(fields.values()) + [op_id]
    db.execute(
        f"UPDATE space_ops SET {assignments}, finished_at = datetime('now') WHERE id = ?",
        vals,
    )


def _mark_op_failed_best_effort(
    db: sqlite3.Connection | None,
    db_path: str | Path,
    op_id: int | None,
    code: str,
    message: str,
) -> None:
    """操作失败后尽量落 failed 终态；若库本身写不进去（如 ENOSPC），放弃。

    放弃也没关系：running 行会在下次启动时被 recover_interrupted_ops 改判。
    """
    if op_id is None:
        return
    try:
        if db is not None:
            try:
                db.rollback()
            except sqlite3.Error:
                pass
            _finish_op(db, op_id, status="failed", error_code=code, error_message=message[:1000])
            db.commit()
            return
    except sqlite3.Error:
        pass
    # 请求连接不可用时，用全新短连接再试一次。
    try:
        fresh = connect(db_path)
        try:
            _finish_op(fresh, op_id, status="failed", error_code=code, error_message=message[:1000])
            fresh.commit()
        finally:
            fresh.close()
    except sqlite3.Error:
        pass


def _classify_sqlite_error(exc: sqlite3.OperationalError) -> tuple[str, int]:
    code = getattr(exc, "sqlite_errorcode", None)
    primary = (int(code) & 0xFF) if isinstance(code, int) else None
    text = str(exc).lower()
    name = (getattr(exc, "sqlite_errorname", "") or "").upper()
    is_full = (
        primary == 13  # SQLITE_FULL
        or "FULL" in name
        or "database or disk is full" in text
        or "no space left" in text
    )
    if is_full:
        return "insufficient_space", 507
    # RLIMIT_FSIZE 注入的 EFBIG 在 SQLite 3.40 上映射成 disk I/O error；
    # 真实磁盘故障/锁等也走这里，统一给可重试的 503。
    return "space_op_failed", 503


def _space_error_message(exc: Exception) -> str:
    return (
        f"SQLite 空间操作未完成：{exc}。"
        "常见原因是卷剩余空间不足（一次性 VACUUM 最高需要约一个主库大小的"
        "回滚日志/临时空间），或进程/容器在执行中被中断。"
        "已提交的演练数据不会损坏或丢失，空间整理/回收均可在排除空间问题后重试。"
    )


# 这两个小函数单独拆出来，方便测试做故障注入。
def _run_incremental_vacuum(vac: sqlite3.Connection, pages: int) -> None:
    # 必须 executescript：CPython execute() 对该 pragma 每次只推进一页。
    vac.executescript(f"PRAGMA incremental_vacuum({int(pages)});")


def _run_reorganize_vacuum(vac: sqlite3.Connection) -> None:
    vac.execute("PRAGMA auto_vacuum = INCREMENTAL")
    vac.execute("VACUUM")


# ---------------------------------------------------------------------------
# 分步回收
# ---------------------------------------------------------------------------

def reclaim_space(
    db: sqlite3.Connection,
    db_path: str | Path,
    max_pages: Any,
    gate: MaintenanceGate | None = None,
) -> dict[str, Any]:
    if gate is not None and gate.is_maintenance():
        raise UseCaseError("maintenance_in_progress", MAINTENANCE_MESSAGE, 503)

    try:
        cap = int(max_pages)
    except (TypeError, ValueError):
        raise UseCaseError("bad_pages", "页数上限必须是正整数（例如 200）。", 400)
    if not 1 <= cap <= MAX_PAGES_LIMIT:
        raise UseCaseError(
            "bad_pages", f"页数上限需在 1 ~ {MAX_PAGES_LIMIT} 之间的整数。", 400
        )

    info = collect_space_info(db_path, db)
    if not info["incremental_ready"]:
        raise UseCaseError(
            "reorganize_required",
            "当前已有卷的 SQLite 还是 "
            f"{info['auto_vacuum_label']}，直接分步回收不会缩小主库文件。"
            "请先在本页“卷空间”面板确认执行一次性整理（VACUUM），完成转换后再分步回收。",
            409,
            {"auto_vacuum": info["auto_vacuum"]},
        )

    op_id = _create_op(db, kind="reclaim", max_pages=cap, status="running")
    db.commit()

    vac = connect_autocommit(db_path)
    try:
        freelist_before = _pragma_int(vac, "freelist_count")
        page_size = _pragma_int(vac, "page_size") or info["page_size"]
        auto_vacuum = _pragma_int(vac, "auto_vacuum")
        pages = min(cap, freelist_before)

        _finish_op(
            db,
            op_id,
            freelist_before=freelist_before,
            page_size=page_size,
            auto_vacuum_before=auto_vacuum,
        )
        db.commit()

        bytes_before = Path(db_path).stat().st_size
        if pages > 0:
            try:
                _run_incremental_vacuum(vac, pages)
            except sqlite3.OperationalError as exc:
                code, status = _classify_sqlite_error(exc)
                message = _space_error_message(exc)
                _mark_op_failed_best_effort(db, db_path, op_id, code, message)
                raise UseCaseError(code, message, status, {"retryable": True}) from exc

        bytes_after = Path(db_path).stat().st_size
        freelist_after = _pragma_int(vac, "freelist_count")
        page_count_after = _pragma_int(vac, "page_count")
    finally:
        vac.close()

    bytes_shrunk = max(0, bytes_before - bytes_after)
    pages_reclaimed = max(0, freelist_before - freelist_after)
    truncated_pages = bytes_shrunk // page_size if page_size else 0

    _finish_op(
        db,
        op_id,
        status="done",
        freelist_after=freelist_after,
        pages_reclaimed=pages_reclaimed,
        bytes_before=bytes_before,
        bytes_after=bytes_after,
        bytes_shrunk=bytes_shrunk,
        truncated_pages=truncated_pages,
        auto_vacuum_after=2,
    )
    db.execute(
        "INSERT INTO audit_log(ok, kind, message) VALUES (1, 'space_reclaim', ?)",
        (
            f"分步回收一步：执行时空闲页 {freelist_before}，上限 {cap}，"
            f"实际回收空闲页 {pages_reclaimed}；主库 {bytes_before}→{bytes_after} 字节，"
            f"实测缩小 {bytes_shrunk} 字节（约 {human_bytes(bytes_shrunk)}）。",
        ),
    )
    db.commit()

    return {
        "op_id": op_id,
        "freelist_before": freelist_before,
        "freelist_after": freelist_after,
        "max_pages": cap,
        "pages_requested": pages,
        "pages_reclaimed": pages_reclaimed,
        "page_size": page_size,
        "page_count_after": page_count_after,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "bytes_shrunk": bytes_shrunk,
        "bytes_shrunk_human": human_bytes(bytes_shrunk),
        "truncated_pages": truncated_pages,
        "nothing_to_reclaim": freelist_before == 0,
    }


# ---------------------------------------------------------------------------
# 一次性整理（旧卷转换）
# ---------------------------------------------------------------------------

def reorganize_space(
    db: sqlite3.Connection,
    db_path: str | Path,
    confirm: Any,
    gate: MaintenanceGate | None = None,
    drain_timeout: float = 30.0,
) -> dict[str, Any]:
    confirmed = confirm is True or str(confirm or "").strip().lower() in {
        "1", "yes", "true", "on", "confirm",
    }
    if not confirmed:
        raise UseCaseError(
            "confirmation_required",
            "一次性整理会重建整个 SQLite 主库，必须由值班员在网页上勾选确认后才能执行。",
            400,
        )

    if gate is not None and gate.is_maintenance():
        raise UseCaseError("maintenance_in_progress", MAINTENANCE_MESSAGE, 503)

    if gate is not None:
        try:
            gate.begin_maintenance(MAINTENANCE_MESSAGE, drain_timeout=drain_timeout)
        except MaintenanceAlreadyActive as exc:
            raise UseCaseError("maintenance_in_progress", MAINTENANCE_MESSAGE, 503) from exc
        except DrainTimeout as exc:
            raise UseCaseError("drain_timeout", str(exc), 503, {"retryable": True}) from exc

    op_id = _create_op(db, kind="reorganize", max_pages=None, status="running")
    db.commit()

    vac: sqlite3.Connection | None = None
    try:
        auto_vacuum_before = collect_space_info(db_path, db).get("auto_vacuum", 0)
        bytes_before = Path(db_path).stat().st_size
        _finish_op(db, op_id, bytes_before=bytes_before, auto_vacuum_before=auto_vacuum_before)
        db.commit()

        vac = connect_autocommit(db_path)
        try:
            _run_reorganize_vacuum(vac)
        except sqlite3.OperationalError as exc:
            code, status = _classify_sqlite_error(exc)
            message = _space_error_message(exc)
            _mark_op_failed_best_effort(db, db_path, op_id, code, message)
            raise UseCaseError(code, message, status, {"retryable": True}) from exc

        auto_vacuum_after = _pragma_int(vac, "auto_vacuum")
        freelist_after = _pragma_int(vac, "freelist_count")
        bytes_after = Path(db_path).stat().st_size
    finally:
        if vac is not None:
            vac.close()
        if gate is not None:
            gate.end_maintenance()

    bytes_shrunk = max(0, bytes_before - bytes_after)
    page_size = _pragma_int(db, "page_size") or 4096
    _finish_op(
        db,
        op_id,
        status="done",
        freelist_before=None,
        freelist_after=freelist_after,
        bytes_before=bytes_before,
        bytes_after=bytes_after,
        bytes_shrunk=bytes_shrunk,
        truncated_pages=bytes_shrunk // page_size,
        page_size=page_size,
        auto_vacuum_after=auto_vacuum_after,
    )
    db.execute(
        "INSERT INTO audit_log(ok, kind, message) VALUES (1, 'space_reorganize', ?)",
        (
            f"一次性整理完成：auto_vacuum {auto_vacuum_before}→{auto_vacuum_after}，"
            f"主库 {bytes_before}→{bytes_after} 字节，实测缩小 {bytes_shrunk} 字节"
            f"（约 {human_bytes(bytes_shrunk)}）；此后可按页分步回收。",
        ),
    )
    db.commit()

    return {
        "op_id": op_id,
        "auto_vacuum_before": auto_vacuum_before,
        "auto_vacuum_after": auto_vacuum_after,
        "bytes_before": bytes_before,
        "bytes_after": bytes_after,
        "bytes_shrunk": bytes_shrunk,
        "bytes_shrunk_human": human_bytes(bytes_shrunk),
        "freelist_after": freelist_after,
    }
