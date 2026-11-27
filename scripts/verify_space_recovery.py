#!/usr/bin/env python3
"""旧卷 + 整理中断 的可复跑实测脚本（标准库；会本机拉起 gunicorn）。

覆盖题目交付前要求的两件事：

A. 一次性整理期间：新写入被 503 退回（maintenance_in_progress），
   GET 查询在 SQLite 锁上等待后仍返回 200；整理结束写入恢复。
B. 对正在执行 reorganize 的 gunicorn 进程组 ``kill -9``（模拟 Pod 被强杀）：
   - SQLite 重启打开后 integrity_check=ok，已提交的样例 Pod 与大数据行都在；
   - 遗留的 space_ops=running 在新进程引导时改判 interrupted；
   - 重启后 /api/state 可查；再次确认整理可成功（重试）；
   - 随后分步回收可成功。

用法::

    python3 scripts/verify_space_recovery.py
    python3 scripts/verify_space_recovery.py --rows 150000 --workdir /tmp/sr

仅用于 Linux 本地/容器实测（用到进程组 SIGKILL）。
"""

from __future__ import annotations

import argparse
import json
import os
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

failures: list[str] = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" -- {detail}" if detail and not ok else ""),
          flush=True)
    if not ok:
        failures.append(name)


def http(base: str, method: str, path: str, body: dict | None = None, timeout: float = 90):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"} if body is not None else {}
    req = urllib.request.Request(base + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read().decode())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode())
    except (urllib.error.URLError, OSError) as exc:
        # 场景 B 里服务进程组被 SIGKILL，在途 reorganize 连接会被直接断开，属预期。
        return 0, {"ok": False, "error": {"code": "connection_dropped", "message": str(exc)}}


def wait_health(base: str, timeout_s: float = 40) -> bool:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(base + "/api/health", timeout=2) as r:
                if r.status == 200:
                    return True
        except Exception:
            time.sleep(0.25)
    return False


def gunicorn_bin() -> str:
    candidate = Path(sys.executable).parent / "gunicorn"
    if candidate.exists():
        return str(candidate)
    found = shutil.which("gunicorn")
    if found:
        return found
    raise RuntimeError("找不到 gunicorn；请先 pip install -r requirements.txt")


def build_old_db(path: Path, rows: int) -> None:
    for suffix in ("", "-journal", "-wal", "-shm"):
        try:
            Path(str(path) + suffix).unlink()
        except FileNotFoundError:
            pass
    from app.db import init_schema  # 仅用其 DDL；调用方环境已装 Flask

    conn = sqlite3.connect(str(path))
    try:
        conn.execute("PRAGMA auto_vacuum = NONE")  # 旧卷模式
        init_schema(conn)
        conn.execute("DROP TABLE IF EXISTS space_ops")  # 旧版本没有空间操作表
        conn.execute("CREATE TABLE biglive(id INTEGER PRIMARY KEY, body TEXT)")
        conn.executemany(
            "INSERT INTO biglive(body) VALUES(?)", [("Z" * 2000,)] * rows
        )
        conn.commit()
        mode = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
    finally:
        conn.close()
    print(f"旧卷已构造：{path}（{rows} 个存活大行，{path.stat().st_size/1e6:.1f} MB，mode={mode}）",
          flush=True)


def start_server(db: Path, port: int, log_path: Path) -> subprocess.Popen:
    env = {**os.environ, "DRILL_DB": str(db)}
    log_f = open(log_path, "wb")
    proc = subprocess.Popen(
        [
            gunicorn_bin(), "--chdir", str(REPO_ROOT),
            "--bind", f"127.0.0.1:{port}",
            "--workers", "1", "--threads", "4", "--no-control-socket",
            "wsgi:application",
        ],
        env=env, stdout=log_f, stderr=subprocess.STDOUT,
        start_new_session=True,
    )
    base = f"http://127.0.0.1:{port}"
    if not wait_health(base):
        log_f.flush()
        print(log_path.read_text(errors="replace")[-2000:])
        raise RuntimeError(f"server on {port} not healthy")
    return proc


def stop_group(proc: subprocess.Popen, sig: int = signal.SIGTERM) -> None:
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError):
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass


def wait_write_503(base: str, seconds: float = 8.0) -> bool:
    deadline = time.time() + seconds
    while time.time() < deadline:
        st, body = http(base, "POST", "/api/plans", {"rs_id": "rs-v1"}, timeout=5)
        if st == 503 and body.get("error", {}).get("code") == "maintenance_in_progress":
            return True
        time.sleep(0.15)
    return False


def scenario_concurrent(db: Path, port: int, log_dir: Path) -> None:
    print("\n" + "=" * 74 + "\n场景 A：整理期间写入 503、查询等待后 200、结束后恢复\n" + "=" * 74)
    proc = start_server(db, port, log_dir / "gun-a.log")
    base = f"http://127.0.0.1:{port}"
    result: dict = {}
    t = threading.Thread(
        target=lambda: result.update(zip(
            ("status", "body"), http(base, "POST", "/api/space/reorganize",
                                     {"confirm": True}, timeout=120))),
        daemon=True,
    )
    t.start()

    got_503 = wait_write_503(base)
    check("整理一开始，新写入收到 503 maintenance_in_progress", got_503)

    t0 = time.time()
    st, body = http(base, "GET", "/api/state", timeout=60)
    latency = time.time() - t0
    check("整理期间 GET /api/state 未被闸门拒绝，等锁后返回 200",
          st == 200 and body.get("ok") is True, f"status={st}")
    print(f"    查询等待/耗时 {latency:.2f}s（VACUUM 持锁时由 busy_timeout 兜底）", flush=True)

    t.join(timeout=120)
    check("reorganize 请求最终 200 且 auto_vacuum=2",
          result.get("status") == 200
          and result.get("body", {}).get("result", {}).get("auto_vacuum_after") == 2,
          str(result)[:300])

    st, _ = http(base, "POST", "/api/plans", {"rs_id": "rs-v1"})
    check("整理结束后写入恢复（生成计划不再 503）", st == 200, f"status={st}")
    stop_group(proc)


def scenario_kill_restart(db: Path, port: int, log_dir: Path, rows: int) -> None:
    print("\n" + "=" * 74 + "\n场景 B：整理中 kill -9 → 重启 → 数据可查、状态改判、可重试\n" + "=" * 74)
    proc = start_server(db, port, log_dir / "gun-b1.log")
    base = f"http://127.0.0.1:{port}"
    result: dict = {}
    t = threading.Thread(
        target=lambda: result.update(zip(
            ("status", "body"), http(base, "POST", "/api/space/reorganize",
                                     {"confirm": True}, timeout=120))),
        daemon=True,
    )
    t.start()
    check("被杀前已进入维护态（观察到写入 503）", wait_write_503(base))

    time.sleep(1.0)  # 让 VACUUM 真正跑起来
    os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        pass
    t.join(timeout=5)
    print("已 kill -9 整个 gunicorn 进程组", flush=True)

    # ---- 不经过应用，直接核对 SQLite 的崩溃恢复结果 ----
    conn = sqlite3.connect(str(db))
    try:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        n_big = conn.execute("SELECT COUNT(*) FROM biglive").fetchone()[0]
        n_pods = conn.execute("SELECT COUNT(*) FROM pods").fetchone()[0]
        op_status = conn.execute(
            "SELECT status FROM space_ops WHERE kind='reorganize' ORDER BY id DESC LIMIT 1"
        ).fetchone()[0]
    finally:
        conn.close()
    check("重启打开后 PRAGMA integrity_check=ok", integrity == "ok", str(integrity))
    check("已提交的大数据行一行不丢", n_big == rows, f"{n_big}/{rows}")
    check("已提交的演练样例 5 个 Pod 仍在", n_pods == 5, f"pods={n_pods}")
    check("被杀时 space_ops 留有 running 记录", op_status == "running", op_status)

    # ---- 重新启动：引导应把 running 改判 interrupted ----
    proc2 = start_server(db, port, log_dir / "gun-b2.log")
    try:
        base2 = f"http://127.0.0.1:{port}"
        st, body = http(base2, "GET", "/api/space")
        ops = body.get("ops", [])
        latest_reorg = next((o for o in ops if o["kind"] == "reorganize"), None)
        check("重启后最新整理记录改判 interrupted",
              st == 200 and latest_reorg is not None
              and latest_reorg["status"] == "interrupted",
              str(latest_reorg)[:200])

        st, body = http(base2, "GET", "/api/state")
        check("重启后 /api/state 200 且 5 Pod 可查",
              st == 200 and len(body["state"]["pods"]) == 5)

        st, body = http(base2, "POST", "/api/space/reorganize", {"confirm": True}, timeout=120)
        check("重启后重试一次性整理成功（200, av=2）",
              st == 200 and body.get("result", {}).get("auto_vacuum_after") == 2,
              str(body)[:300])

        # 制造空闲页（删除大表），验证“回收也可重试/执行”。
        raw = sqlite3.connect(str(db))
        raw.execute("DROP TABLE biglive")
        raw.commit()
        free = raw.execute("PRAGMA freelist_count").fetchone()[0]
        raw.close()
        print(f"删除 biglive 后空闲页={free}", flush=True)

        st, body = http(base2, "POST", "/api/space/reclaim", {"max_pages": 300})
        r = body.get("result", {})
        check("中断后分步回收可执行且不超过 300 页上限",
              st == 200 and r.get("pages_reclaimed", 999) <= 300
              and (r.get("nothing_to_reclaim") or r.get("bytes_shrunk", 0) > 0),
              str(body)[:300])
        if st == 200:
            print(f"    回收：实回收 {r.get('pages_reclaimed')} 空闲页，"
                  f"主库实际缩小 {r.get('bytes_shrunk')} 字节", flush=True)

        st, body = http(base2, "GET", "/api/state")
        check("回收后演练数据仍可查（2 RS / 5 Pod）",
              st == 200 and len(body["state"]["replicasets"]) == 2
              and len(body["state"]["pods"]) == 5)
    finally:
        stop_group(proc2)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--workdir", default="/tmp/space-recovery-verify")
    ap.add_argument("--rows", type=int, default=150000)
    ap.add_argument("--port", type=int, default=5060)
    args = ap.parse_args()

    work = Path(args.workdir)
    work.mkdir(parents=True, exist_ok=True)
    db_a = work / "concurrent-old.db"
    db_b = work / "kill-old.db"

    build_old_db(db_a, args.rows)
    scenario_concurrent(db_a, args.port, work)

    build_old_db(db_b, args.rows)
    scenario_kill_restart(db_b, args.port + 1, work, args.rows)

    print("\n" + "=" * 74)
    if failures:
        print(f"验证未全部通过：{len(failures)} 项 -> {failures}")
        return 1
    print("旧卷 / 并发查询 / 整理中断重启恢复 全部实测通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
