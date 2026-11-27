# 卷空间分步回收 — 交付与实测说明

日期：2026-11-27　形态：沿用 Flask 3 + SQLite + Docker Compose（单 gunicorn worker / 4 线程）。
本次只新增“SQLite 空闲页分步回收 + 旧卷一次性整理 + 中断/空间不足恢复”，原有交接/计划能力与 12 个用例全部保持不变并继续通过。

## 1. 需求对照

| 题目要求 | 实现位置 | 说明 / 证据 |
| --- | --- | --- |
| 首页输入页数上限 | `templates/index.html` ⑤ 面板 `form[action=/space/reclaim]` 的 `max_pages`；API `POST /api/space/reclaim {"max_pages":N}` | 数字框 `min=1 max=1000000`，后端再次校验，非法值 `400 bad_pages`（5 个参数化用例） |
| 分步收回，每步以执行时空闲页数为准，最多回收指定页数 | `app/space.py::reclaim_space()` | 建操作记录后，在**专用 autocommit 连接**上读 `PRAGMA freelist_count` 作为 `freelist_before`，`pages=min(cap, freelist_before)`，执行 `PRAGMA incremental_vacuum(pages)`；`pages_reclaimed = freelist_before-freelist_after`，实测恒 `<= max_pages`（用例 `test_stepwise_capped_reclaim...`） |
| 页面报主库实际缩小字节 | 同上，执行前后 `Path.stat().st_size` 得 `bytes_before/after/bytes_shrunk`；首页 flash、操作记录表、`/api/space` 均展示 | 刻意不用 `页数*page_size` 推算：SQLite freelist trunk 会造成物理截断页数与 freelist 减少量有零头差异（实测 200 空闲页对应 201 物理页 / 823296 字节），所以字节一律实测 |
| 两步之间可照常交接 Pod、执行副本计划 | 无特殊锁，回收是短操作；用例 `test_normal_handover_and_plan_work_between_reclaim_steps`；`space_demo.py` 在步间真实跑“生成计划→交接→旧计划 409 退回→重算执行”和扩/缩容循环 | 本地样例 28 项 PASS、HTTP 样例全部 PASS |
| 已有卷先做一次性整理，网页提示并让值班员确认 | 首页 `needs_reorganize` 时只显示黄色整理框 + 必填勾选 `confirm=1`；`POST /space/reorganize`、`POST /api/space/reorganize {"confirm":true}` | NONE 模式隐藏回收框；不勾选/不传 confirm → `400 confirmation_required`；整理前调回收 → `409 reorganize_required`。真实 git HEAD 旧代码生成的旧卷实测 10 项全 PASS（`docs/old-volume-output.txt`） |
| 整理前先让已受理写入结束 | `app/maintenance.py` + `before_request` 计数 + `reorganize_space(begin_maintenance/drain)` | 除整理入口外的不安全请求在 `before_request` 登记在途计数；`begin_maintenance` 先置维护态（新写入立即被拒），再 `Condition` 等待在途计数归零。用例 `test_drain_waits_for_accepted_writer_then_reorg_http_200`、`test_drain_times_out_and_restores_gate` |
| 期间可以查询 | GET/HEAD/OPTIONS 不被闸门拦截；连接设 `busy_timeout=15000`，整理连接 30000；意外锁错误有 `sqlite3.OperationalError` 处理器给可重试 503/页面提示 | 308MB 旧卷 VACUUM 期间实测 `GET /api/state` 等待 **6.54s** 后 `200`（`docs/space-verification-output.txt` 场景 A）；513MB 极限实验中 SELECT 等 12.4s 后成功 |
| 新写入明确退回、提示稍后重试 | `before_request` 维护态：API `503 {"code":"maintenance_in_progress","retryable":true}` + `Retry-After`；表单 flash 中文提示并 302 回 `#space-panel` | 用例 `test_maintenance_mode_rejects_writes_but_allows_reads`；场景 A 实测收到 503；整理结束后写入恢复 200 |
| 空间不足或中断后，重启已提交数据可查可用、回收可重试 | `space_ops` 表记录每次操作；启动 `recover_interrupted_ops()` 把遗留 `running` 改判 `interrupted`；SQLite 自身崩溃恢复保证已提交数据；失败落 `failed`，均带重试入口 | kill -9 gunicorn 进程组实测：`integrity_check=ok`、150000 大行 + 5 Pod 不丢、running→interrupted、重启可查、重试整理 200、再回收 300 页缩小 1228800 字节（场景 B，14 项 PASS）。用例 `test_restart_marks_running_op_interrupted_and_retry_succeeds`、`test_insufficient_space_is_507_and_retry_marks_done` |
| 沿用 Docker Compose | `docker-compose.yml` / `Dockerfile` 不改启动方式；`scripts/` 经 `COPY . .` 进镜像且未被 `.dockerignore` 排除 | YAML 解析通过：`5000:5000`、`drill-data:/data`、`DRILL_DB=/data/drill.db`、healthcheck 都在。沙箱无 docker daemon，未实跑 `compose up`，用与 Dockerfile 完全相同的 gunicorn 参数实测 |
| 一份能演示分步回收的本地样例 | `scripts/space_demo.py`：`prepare` / `local` / `http` 三个子命令 | `docs/space-demo-output.txt`：4 步 ×150 页，28 项 PASS，合计实测缩小 2461696 字节 |
| 完工前核对改动、试跑旧卷与整理中断、写明结果与未完成项 | 本文件 + `docs/*-output.txt`；改动清单见第 5 节 | 全量 **30 passed**；旧卷 10 项、恢复 14 项、原冒烟 22 项均 PASS |

## 2. 关键 SQLite 事实（都在本机 SQLite 3.40.1 / Python 3.11 实测确认）

1. 全新库必须在**建表之前**执行 `PRAGMA auto_vacuum=INCREMENTAL`，才会出生为模式 2；已存在的 NONE 库仅 `SET auto_vacuum=INCREMENTAL` 而不 VACUUM，新模式**不会持久化**（新连接读到仍是 0，`incremental_vacuum` 空操作）。所以旧卷必须走一次性 `VACUUM`。
2. `PRAGMA freelist_count` 是执行瞬间的权威空闲页数；`PRAGMA incremental_vacuum(N)` 最多从 freelist 移除 N 页。
3. **CPython 驱动坑（重要）**：`cursor.execute("PRAGMA incremental_vacuum(500)")` 在本机每次只推进 **1 页**（与 N 无关）；`executescript("PRAGMA incremental_vacuum(500);")` 才一次性按 N 走完。因此 `app/space.py` 统一用 `connect_autocommit()`（`isolation_level=None`）+ `executescript`，避免被 Python 隐式事务/step 行为影响。
4. freelist 减少页数与文件物理截断页数可能差 0~数个 trunk 零头页（N=200 时物理截断 200 或 201；全部收完时差得略多）。这正是题目要求“报实际缩小字节”的原因：以 `os.path.getsize` 前后差值为准。
5. VACUUM / incremental_vacuum 中途 `kill -9` 是安全的：SQLite 回滚日志在下次打开时恢复。513MB、250000 存活行的库上，在 VACUUM 的 0.5s / 2s / 6s 三个时点 SIGKILL，重开均 `integrity_check=ok`、行数/标记行不丢，再跑 VACUUM 成功；incremental 中途 kill 后，首次打开 freelist 不变（该步回滚），随后 `incremental_vacuum(500)` 正常缩小 2052096 字节、freelist 恰减 500。
6. “空间不足”注入：对子进程设 `RLIMIT_FSIZE` 并忽略 `SIGXFSZ`，VACUUM 抛 `sqlite3.OperationalError: disk I/O error`（EFBIG 在 3.40.1 的映射），原库大小/`integrity_check`/行数/模式 0 均不变，解除限制后重试成功。真实 ENOSPC 文案 `database or disk is full` / SQLITE_FULL 会被分类为 `insufficient_space`（HTTP 507）。
7. VACUUM 主要在主库同目录写回滚日志（kill 实验可见 `<db>-journal`），所以需要的是 **Docker 命名卷 `/data` 的剩余空间**，不需要额外设置 TMPDIR。

## 3. 页面 / API 行为摘要

- 首页 ⑤ 面板：文件路径、精确字节 + 人类可读、磁盘块占用、`page_size/page_count/freelist_count`、估算可回收、`auto_vacuum` 徽标；旧卷黄色确认框；增量模式页数输入框；最近 8 条 `space_ops`（类型/状态/上限/空闲前后/字节前后/实测缩小/错误/重试按钮）。
- 状态码约定：`400 bad_pages|confirmation_required`、`409 reorganize_required`、`503 maintenance_in_progress|drain_timeout|space_op_failed|db_busy`、`507 insufficient_space`；空间类错误都带 `retryable=true`。
- “重置样例”刻意**不** VACUUM、**不**改 auto_vacuum 模式，并清空 `space_ops`：DROP 表产生 freelist，正好保留“多次重置后有空闲页待回收”的演练场景；旧 NONE 卷重置后仍是 NONE、仍提示先整理。

## 4. 实测结果（2026-11-27，本沙箱）

环境：Python 3.11.2；Flask 3.1.3 / pytest 9.2.0 / gunicorn 27.0.1 装在 `/tmp/drill-venv`；SQLite 3.40.1。

- **单元/接口测试：30 passed**（原 12 + 新增 18）。原始：`docs/pytest-output.txt`。
- **原 HTTP 冒烟（真实 gunicorn `--workers 1 --threads 4`）：22 项 PASS**。原始：`docs/smoke-output.txt`。
- **分步回收样例** `space_demo.py local --steps 4 --max-pages 150`：28 项 PASS，四步字节缩小约 `[614400, 614400, 618496, 614400]`，合计 **2461696 字节**；HTTP 模式对 gunicorn `--steps 5 --max-pages 250` 合计 **5128192 字节**。原始：`docs/space-demo-output.txt`（文件内为 local 全量）。
- **旧卷兼容（git HEAD 真实旧代码造卷 → 新代码 gunicorn）：10 项 PASS**：识别 mode0/needs_reorg、旧数据 2RS/5Pod 可查、首页确认框、回收 409、未确认 400、确认整理 200（实测缩小 49152 字节，0→2）、整理后交接/计划/回收可用、重启后交接结果仍在。原始：`docs/old-volume-output.txt`。
- **整理并发 + kill -9 重启恢复：14 项 PASS**：场景 A 写入 503、GET 等锁 6.54s 后 200、整理 200、写恢复；场景 B 150000 行 / 308MB 旧卷整理中杀进程组，`integrity_check=ok`、行数全在、running 留痕、重启改判 interrupted、重试整理成功、回收 300 页缩小 1228800 字节。原始：`docs/space-verification-output.txt`。
- `python -m compileall app scripts tests` 通过。

复跑方式：

```bash
python3 -m pytest -v
python3 scripts/space_demo.py local
python3 scripts/verify_space_recovery.py            # 自起 gunicorn，约 1~2 分钟
# 旧卷 HTTP 记录中的流程也可用 space_demo.py http 对任意运行中的服务复跑
```

## 5. 实际改动清单（相对基线提交 ee569f9 工作区核对）

修改：

- `app/db.py`：SCHEMA 增 `space_ops`；`connect()` 加 `busy_timeout`；新增 `connect_autocommit()`、`database_is_fresh()`、`bootstrap_database()`（仅全新库设 INCREMENTAL）；`reset_to_seed()` 一并 DROP `space_ops` 且明确不 VACUUM/不改模式。
- `app/__init__.py`：进程内 `MaintenanceGate`、`before_request` 写入门、teardown 计数释放、启动中断恢复、`_full_snapshot()`、网页与 JSON 的 space 路由、`OperationalError` 友好处理、`human_size` 过滤器。
- `app/templates/index.html`：新增 ⑤ 卷空间面板（约 +176 行），原“交接记录+审计”改为 ⑥。
- `app/static/style.css`：追加空间面板样式。
- `README.md`、`.gitignore`（忽略 `demo-space/`）。

新增：

- `app/maintenance.py`：维护态闸门 + 在途写入排空（drain）+ 并发整理互斥（`MaintenanceAlreadyActive`）。
- `app/space.py`（约 470 行）：度量 / 分步回收 / 一次性整理 / 故障分类与 best-effort 终态。
- `tests/test_space.py`（18 用例）。
- `scripts/space_demo.py`、`scripts/verify_space_recovery.py`。
- `docs/SPACE_DELIVERY.md`、`docs/space-demo-output.txt`、`docs/space-verification-output.txt`、`docs/old-volume-output.txt`，并刷新 `pytest-output.txt` / `smoke-output.txt`。

未删除或改写任何既有业务语义；既有 12 个用例与 22 项冒烟无需修改即通过。按约定**没有创建 git commit**。

## 6. 未完成项 / 限制（如实说明）

1. **沙箱内没有 docker / docker compose 可执行程序与 daemon**，未真实执行 `docker compose up --build`。已做的等价验证：compose YAML 解析与字段核对；用 Dockerfile CMD 的同款 gunicorn 参数（`--workers 1 --threads 4 --no-control-socket wsgi:application`）真实起服务并跑通冒烟、HTTP 分步演示、旧卷与 kill 恢复；确认 `scripts/` 在镜像构建上下文内。首次在有 Docker 的机器构建仍需访问 PyPI / Docker Hub。
2. **写入闸门是单进程内协调**，依赖 Compose/Dockerfile 已固定的 `--workers 1`。若改成多 gunicorn worker 或多副本共享同一网络盘上的 SQLite，进程内计数不能跨进程排空，需要改用 SQLite 锁/独立维护租约；本演练不涉及。
3. **完整 VACUUM 期间查询会阻塞在 SQLite 锁上**（不是并行读写完全不阻塞），但不会被维护态拒绝，锁等待后成功；实测 308MB 约等 6.5s、513MB 约等 12.4s。若卷极大/磁盘极慢导致超过 `busy_timeout`（请求连接 15s），会得到可重试的 `db_busy` 提示而不是 500。分步 `incremental_vacuum(N)` 因为有页数上限，持锁时间短得多。
4. “最多 N 页”精确作用于 SQLite 的 freelist 移除页数与 pragma 参数；文件物理截断可能因 trunk 页有 ±几页零头，页面以实测字节为准并同时展示两个口径。
5. **空间不足用 `RLIMIT_FSIZE` 注入 EFBIG 验证**（环境无免密 root、不能挂小容量块设备做真实 ENOSPC）；真实 ENOSPC 的错误文案/SQLITE_FULL 分类路径有代码与单测覆盖（monkeypatch 抛 “database or disk is full” → 507）。
6. 未做真实浏览器截图/像素走查；各状态（新库、旧卷提示、维护态、完成、失败、中断+重试）的 HTML 均通过 Flask test client 与真实 gunicorn 抓取断言关键中文标记。
7. 仍是教学演练模型：无鉴权、单用户；审计/空间记录只展示最近若干条，未分页。`reset` 会清空空间操作历史（文件级 freelist 不清），这是“回到初始样例”的有意设计。
