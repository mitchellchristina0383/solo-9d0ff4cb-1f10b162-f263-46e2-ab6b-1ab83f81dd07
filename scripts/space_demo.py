#!/usr/bin/env python3
"""分步回收 SQLite 空闲页的本地样例（标准库 + 可选 Flask test client）。

三种用法
========

1) 一条龙本地样例（推荐，无需起服务）::

       python3 scripts/space_demo.py local --steps 4 --max-pages 200

   会在 ``demo-space/drill.db`` 准备约 3000 个空闲页，然后用 Flask test client
   真实走 JSON API：先回收一步，再穿插“交接 + 旧计划退回 + 重算执行”，
   之后每两步之间做一轮扩/缩容计划，逐步报告主库实际缩小的字节数。

2) 给一个已存在的库准备空闲页（可在 gunicorn / compose 运行时执行）::

       python3 scripts/space_demo.py prepare --db /data/drill.db --pages 4000

3) 对正在运行的服务（本机或 http://localhost:5000）驱动同样的分步演示::

       python3 scripts/space_demo.py http --base-url http://127.0.0.1:5000 \
           --steps 5 --max-pages 300

   Docker Compose 下准备卷内空闲页::

       docker compose exec web python scripts/space_demo.py prepare \
           --db /data/drill.db --pages 4000
       python3 scripts/space_demo.py http --steps 5 --max-pages 300

说明：脚本里的 HTTP 调用只使用标准库；``local`` 子命令需要本项目依赖（Flask）。
"""

from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import urllib.error
import urllib.request
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

UID1 = "10000000-0000-4000-8000-000000000001"
RS_OLD = "rs-v1"
RS_NEW = "rs-v2"

failures: list[str] = []
step_rows: list[dict] = []


def check(name: str, condition: bool, detail: str = "") -> None:
    print(f"[{'PASS' if condition else 'FAIL'}] {name}"
          + (f" -- {detail}" if detail and not condition else ""))
    if not condition:
        failures.append(name)


def line(title: str) -> None:
    print("\n" + "=" * 74 + f"\n{title}\n" + "=" * 74)


# ---------------------------------------------------------------------------
# 空闲页准备
# ---------------------------------------------------------------------------

def prepare_churn(db_path: str | Path, pages: int = 3000) -> dict:
    """建一个大表 -> 批量写入 -> DROP，使大量页进入 freelist。幂等。"""
    path = Path(db_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    is_new = (not path.exists()) or path.stat().st_size == 0

    conn = sqlite3.connect(str(path), timeout=30)
    try:
        conn.execute("PRAGMA busy_timeout=30000")
        if is_new:
            # 独立 prepare 一个尚不存在的库时，直接出生为增量模式，
            # 这样服务首次引导不会再要求一次性整理。
            conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        mode = conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        conn.execute("DROP TABLE IF EXISTS space_demo_bulk")
        conn.execute(
            "CREATE TABLE space_demo_bulk(id INTEGER PRIMARY KEY, body TEXT)"
        )
        # 约 4000 字节/行 ≈ 每页一行，pages 行制造 pages 量级的空闲页。
        conn.executemany(
            "INSERT INTO space_demo_bulk(body) VALUES (?)",
            [("K" * 4000,) for _ in range(max(1, int(pages)))],
        )
        conn.commit()
        before_size = path.stat().st_size
        conn.execute("DROP TABLE space_demo_bulk")  # 与“重置样例”同样的 DROP
        conn.commit()
        free = conn.execute("PRAGMA freelist_count").fetchone()[0]
        page_count = conn.execute("PRAGMA page_count").fetchone()[0]
        page_size = conn.execute("PRAGMA page_size").fetchone()[0]
    finally:
        conn.close()

    info = {
        "db_path": str(path),
        "auto_vacuum": mode,
        "freelist_count": free,
        "page_count": page_count,
        "page_size": page_size,
        "file_bytes": path.stat().st_size,
        "before_drop_bytes": before_size,
    }
    print(
        f"已准备空闲页：{path}\n"
        f"  auto_vacuum={mode}  freelist_count={free}  page_count={page_count}\n"
        f"  文件 {info['file_bytes']} 字节（约 {info['file_bytes']/1e6:.1f} MB）"
    )
    if mode != 2:
        print("  ⚠ 该库不是 INCREMENTAL 模式；HTTP 演示会先代为确认一次性整理，"
              "网页上则需要值班员勾选确认。")
    return info


# ---------------------------------------------------------------------------
# 两种调用适配器：真实 HTTP / Flask test client
# ---------------------------------------------------------------------------

class HttpApi:
    def __init__(self, base_url: str) -> None:
        self.base = base_url.rstrip("/")

    def call(self, method: str, path: str, body: dict | None = None):
        data = None
        headers = {}
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(
            self.base + path, data=data, headers=headers, method=method
        )
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.status, json.loads(resp.read().decode())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read().decode())


class ClientApi:
    def __init__(self, db_path: str | Path) -> None:
        from app import create_app  # 延迟导入，http/prepare 子命令不需要 Flask

        self.app = create_app(str(db_path))
        self.app.config.update(TESTING=True)
        self.c = self.app.test_client()

    def call(self, method: str, path: str, body: dict | None = None):
        fn = getattr(self.c, method.lower())
        if body is None:
            resp = fn(path)
        else:
            resp = fn(path, json=body)
        return resp.status_code, resp.get_json()


# ---------------------------------------------------------------------------
# 共享演示流程
# ---------------------------------------------------------------------------

def _data(body: dict) -> dict:
    return body.get("result") or body.get("state") or {}


def normal_activity(api, round_index: int) -> None:
    """两步回收之间的“照常业务”：第 0 轮演交接+旧计划退回，之后做扩缩容循环。"""
    if round_index == 0:
        line("间隔活动 A：生成计划 → 交接 UID1 → 旧计划应被退回 → 重算并执行")
        st, body = api.call("POST", "/api/plans", {"rs_id": RS_OLD})
        check("生成 web-v1 初始 +1 计划", st == 200 and body["result"]["add_count"] == 1, str(body))
        stale_plan = body["result"]["plan_id"]

        st, body = api.call("POST", "/api/handover",
                            {"pod_uid": UID1, "target_rs_id": RS_NEW})
        check("交接 UID1 → web-v2 成功", st == 200 and body.get("ok"), str(body)[:200])

        st, body = api.call("POST", f"/api/plans/{stale_plan}/execute")
        check("交接后执行旧计划被 409 stale_plan 退回",
              st == 409 and body["error"]["code"] == "stale_plan", str(body)[:200])

        st, body = api.call("POST", "/api/plans", {"rs_id": RS_OLD})
        check("按当前状态重新生成计划", st == 200, str(body)[:200])
        new_plan = body["result"]["plan_id"]
        st, body = api.call("POST", f"/api/plans/{new_plan}/execute")
        check("重算后的计划执行成功", st == 200 and body.get("ok"), str(body)[:200])
        return

    line(f"间隔活动 {chr(65 + round_index)}：一轮扩容到 5 再缩回 4（生成并立即执行计划）")
    for desired in (5, 4):
        st, _ = api.call("POST", f"/api/rs/{RS_OLD}/desired", {"desired": desired})
        check(f"设置 web-v1 desired={desired}", st == 200)
        st, body = api.call("POST", "/api/plans", {"rs_id": RS_OLD})
        check(f"desired={desired} 生成计划", st == 200, str(body)[:200])
        pid = body["result"]["plan_id"]
        st, body = api.call("POST", f"/api/plans/{pid}/execute")
        check(f"desired={desired} 计划执行成功", st == 200 and body.get("ok"), str(body)[:200])

    st, body = api.call("GET", "/api/state")
    check("活动后 GET /api/state 正常且 Pod 数合理",
          st == 200 and 4 <= len(body["state"]["pods"]) <= 8,
          f"pods={len(body.get('state', {}).get('pods', []))}")


def reclaim_one_step(api, max_pages: int, step_no: int) -> bool:
    st, body = api.call("POST", "/api/space/reclaim", {"max_pages": max_pages})
    if st != 200:
        check(f"第 {step_no} 步回收成功", False, json.dumps(body, ensure_ascii=False)[:300])
        return False
    r = body["result"]
    step_rows.append(r)
    print(
        f"  第 {step_no} 步：执行时空闲页={r['freelist_before']}，上限={r['max_pages']}，"
        f"实回收空闲页={r['pages_reclaimed']}\n"
        f"         主库 {r['bytes_before']} → {r['bytes_after']} 字节，"
        f"★实际缩小 {r['bytes_shrunk']} 字节（{r['bytes_shrunk_human']}，"
        f"物理截断 {r['truncated_pages']} 页）"
    )
    check(
        f"第 {step_no} 步不超过上限且报告正的缩小字节（或确实无空闲页）",
        r["pages_reclaimed"] <= max_pages
        and (r["nothing_to_reclaim"] or r["bytes_shrunk"] > 0),
        json.dumps(r, ensure_ascii=False)[:200],
    )
    return not r["nothing_to_reclaim"]


def run_demo(api, steps: int, max_pages: int) -> int:
    line("0. 健康检查 + 恢复规范样例（POST /api/reset）")
    st, _ = api.call("GET", "/api/health")
    check("GET /api/health", st == 200)
    st, _ = api.call("POST", "/api/reset")
    check("POST /api/reset 200（从规范 2RS/5Pod 开始；reset 本身 DROP 表也会产生空闲页）",
          st == 200)

    st, body = api.call("GET", "/api/space")
    space = body["space"]
    print("整理前空间状态：")
    print(json.dumps({k: space[k] for k in (
        "db_path", "file_bytes", "page_size", "page_count",
        "freelist_count", "auto_vacuum", "incremental_ready")},
        ensure_ascii=False, indent=2))

    if space["needs_reorganize"]:
        line("检测到 NONE 旧卷：先确认一次性整理（网页上必须值班员勾选）")
        st, body = api.call("POST", "/api/space/reorganize", {"confirm": True})
        check("一次性整理 200 且 auto_vacuum→2",
              st == 200 and body["result"]["auto_vacuum_after"] == 2,
              json.dumps(body, ensure_ascii=False)[:300])
        space = api.call("GET", "/api/space")[1]["space"]

    line(f"1. 开始 {steps} 步分步回收，每步上限 {max_pages} 页，步间穿插正常演练业务")
    for i in range(1, steps + 1):
        reclaim_one_step(api, max_pages, i)
        if i < steps:
            normal_activity(api, i - 1)

    line("汇总")
    total = sum(r["bytes_shrunk"] for r in step_rows)
    print(f"共执行 {len(step_rows)} 步，各步实测缩小字节："
          f"{[r['bytes_shrunk'] for r in step_rows]}")
    print(f"分步回收合计实测缩小：{total} 字节（约 {total/1024:.1f} KB）")
    check("至少有一步真实缩小了主库", total > 0)

    st, body = api.call("GET", "/api/space")
    check("结束后 /api/space 仍可查询", st == 200)
    st, body = api.call("GET", "/api/state")
    check("结束后演练数据仍可查（2 个 RS）",
          st == 200 and len(body["state"]["replicasets"]) == 2)

    if failures:
        print(f"\n{len(failures)} 项失败：{failures}")
        return 1
    print("\n分步回收样例全部符合预期 ✅")
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="SQLite 分步回收本地样例")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_prep = sub.add_parser("prepare", help="在指定库制造空闲页")
    p_prep.add_argument("--db", required=True)
    p_prep.add_argument("--pages", type=int, default=3000)

    p_local = sub.add_parser("local", help="进程内 Flask test client 一条龙演示")
    p_local.add_argument("--db", default=str(REPO_ROOT / "demo-space" / "drill.db"))
    p_local.add_argument("--pages", type=int, default=3000)
    p_local.add_argument("--steps", type=int, default=4)
    p_local.add_argument("--max-pages", type=int, default=200)
    p_local.add_argument("--keep", action="store_true",
                         help="复用已有 demo 库（默认先删除，保证从增量新库开始）")

    p_http = sub.add_parser("http", help="对运行中的服务驱动演示")
    p_http.add_argument("--base-url", default="http://127.0.0.1:5000")
    p_http.add_argument("--steps", type=int, default=5)
    p_http.add_argument("--max-pages", type=int, default=300)

    args = parser.parse_args(argv)

    if args.cmd == "prepare":
        prepare_churn(args.db, args.pages)
        return 0

    if args.cmd == "local":
        dbp = Path(args.db)
        if not args.keep:
            for suffix in ("", "-journal", "-wal", "-shm"):
                try:
                    Path(str(dbp) + suffix).unlink()
                except FileNotFoundError:
                    pass
        # 先 create_app 让新库出生即 INCREMENTAL 并播种，再制造空闲页。
        api = ClientApi(dbp)
        prepare_churn(dbp, args.pages)
        return run_demo(api, args.steps, args.max_pages)

    if args.cmd == "http":
        api = HttpApi(args.base_url)
        return run_demo(api, args.steps, args.max_pages)

    return 2


if __name__ == "__main__":
    sys.exit(main())
