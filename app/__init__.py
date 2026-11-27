"""Flask 应用入口：服务端渲染页面 + JSON API。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

from flask import (
    Flask,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    url_for,
)

from .db import bootstrap_database, connect, reset_to_seed
from .maintenance import MaintenanceGate
from .services import (
    UseCaseError,
    build_snapshot,
    create_conflict_rs,
    discard_plan,
    execute_plan,
    generate_plan,
    handover,
    remove_drill_rs,
    set_desired,
)
from .space import (
    MAINTENANCE_MESSAGE,
    collect_space_info,
    human_bytes,
    last_reorganize_state,
    recent_ops,
    reclaim_space,
    recover_interrupted_ops,
    reorganize_space,
)

# 不经过通用写入计数、由视图内部自行做 drain 的整理入口（endpoint 名）。
_REORG_ENDPOINTS = {"web_reorganize", "api_reorganize"}
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def _default_db_path() -> str:
    return os.environ.get("DRILL_DB", str(Path.cwd() / "drill.db"))


def create_app(db_path: str | Path | None = None) -> Flask:
    app = Flask(__name__)
    app.config["SECRET_KEY"] = os.environ.get("SECRET_KEY", "local-drill-secret")
    app.config["DB_PATH"] = str(db_path or _default_db_path())
    # 测试可缩短排空等待；真实环境给足在途短事务结束时间。
    app.config.setdefault("DRAIN_TIMEOUT", float(os.environ.get("DRAIN_TIMEOUT", "30")))
    maintenance_gate = MaintenanceGate()
    app.extensions["maintenance_gate"] = maintenance_gate

    def get_db() -> sqlite3.Connection:
        if "db" not in g:
            g.db = connect(app.config["DB_PATH"])
        return g.db

    @app.before_request
    def _write_gate():
        """维护态下，除“确认整理”自身外的所有写入一律 503/退回；查询放行。"""
        g.write_counted = False
        if request.method not in _UNSAFE_METHODS:
            return None
        if request.endpoint in _REORG_ENDPOINTS:
            return None
        if not maintenance_gate.enter_writer():
            retry_after = 20
            if request.path.startswith("/api/"):
                resp = jsonify(
                    ok=False,
                    error={
                        "code": "maintenance_in_progress",
                        "message": MAINTENANCE_MESSAGE,
                        "retryable": True,
                    },
                )
                resp.status_code = 503
                resp.headers["Retry-After"] = str(retry_after)
                return resp
            _flash(MAINTENANCE_MESSAGE, "error")
            return redirect(url_for("index") + "#space-panel")
        g.write_counted = True
        return None

    @app.teardown_appcontext
    def close_db(exc: BaseException | None) -> None:
        db = g.pop("db", None)
        if db is not None:
            db.close()
        if g.get("write_counted"):
            maintenance_gate.leave_writer()

    # 启动即建表/迁移、全新库播种，并把上次进程遗留的 running 空间操作改判中断。
    bootstrap_db = bootstrap_database(app.config["DB_PATH"])
    try:
        recover_interrupted_ops(bootstrap_db)
    finally:
        bootstrap_db.close()

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------

    def _full_snapshot() -> dict:
        """演练快照 + 卷空间指标/操作记录 + 维护态，页面与 /api/state 共用。"""
        db = get_db()
        snapshot = build_snapshot(db)
        snapshot["space"] = collect_space_info(app.config["DB_PATH"], db)
        snapshot["space_ops"] = recent_ops(db, limit=8)
        snapshot["last_reorganize"] = last_reorganize_state(db)
        snapshot["maintenance"] = maintenance_gate.status()
        return snapshot

    @app.get("/")
    def index():
        snapshot = _full_snapshot()
        return render_template("index.html", s=snapshot)

    def redirect_back(anchor: str = "top"):
        return redirect(url_for("index") + (f"#{anchor}" if anchor else ""))

    @app.post("/handover")
    def web_handover():
        try:
            result = handover(
                get_db(),
                request.form.get("pod_uid", ""),
                request.form.get("target_rs_id", ""),
            )
        except UseCaseError as exc:
            _flash(exc.message, "error")
        else:
            _flash(
                f"交接成功：{result['pod_name']} 已由旧组移交给新控制器，"
                f"UID 与就绪状态保留，仍命中 shop-svc；"
                f"两边期望副本数已联动（旧组 {result['source_desired']}，"
                f"新组 {result['target_desired']}）。",
                "ok",
            )
        return redirect_back("handover-panel")

    @app.post("/rs/<rs_id>/desired")
    def web_set_desired(rs_id: str):
        try:
            set_desired(get_db(), rs_id, request.form.get("desired"))
        except UseCaseError as exc:
            _flash(exc.message, "error")
        else:
            _flash("期望副本数已更新；此前计划若依据变化，执行时会被退回。", "ok")
        return redirect_back("rs-" + rs_id)

    @app.post("/plans/generate")
    def web_generate_plan():
        rs_id = request.form.get("rs_id", "")
        try:
            result = generate_plan(get_db(), rs_id)
        except UseCaseError as exc:
            _flash(exc.message, "error")
            return redirect_back("plans")
        _flash(f"已生成计划 #{result['plan_id']}（待执行）：{result['summary']}", "ok")
        return redirect_back("plan-" + str(result["plan_id"]))

    @app.post("/plans/<int:plan_id>/execute")
    def web_execute_plan(plan_id: int):
        try:
            result = execute_plan(get_db(), plan_id)
        except UseCaseError as exc:
            # 关键路径：过期计划在这里被置为 returned，并提示重新计算。
            _flash(exc.message, "error")
            return redirect_back("plan-" + str(plan_id))
        _flash(f"计划 #{plan_id} 已执行：{result['result']}", "ok")
        return redirect_back("plan-" + str(plan_id))

    @app.post("/plans/<int:plan_id>/discard")
    def web_discard_plan(plan_id: int):
        try:
            discard_plan(get_db(), plan_id)
        except UseCaseError as exc:
            _flash(exc.message, "error")
        return redirect_back("plans")

    @app.post("/drill/conflict/<kind>")
    def web_conflict(kind: str):
        try:
            preset = create_conflict_rs(get_db(), kind)
        except UseCaseError as exc:
            _flash(exc.message, "error")
        else:
            _flash(f"已加入冲突演练 ReplicaSet：{preset['name']}，可在交接面板选择它试跑。", "ok")
        return redirect_back("handover-panel")

    @app.post("/drill/remove/<rs_id>")
    def web_remove_drill(rs_id: str):
        try:
            remove_drill_rs(get_db(), rs_id)
        except UseCaseError as exc:
            _flash(exc.message, "error")
        else:
            _flash("演练 ReplicaSet 已移除。", "ok")
        return redirect_back("rs-" + rs_id)

    @app.post("/reset")
    def web_reset():
        reset_to_seed(get_db())
        _flash("已重置为初始样例：2 个 ReplicaSet、5 个 Pod、1 个 Service。", "ok")
        return redirect_back("top")

    # ------------------------------------------------------------------
    # 卷空间：分步回收 + 旧卷一次性整理（网页表单）
    # ------------------------------------------------------------------

    @app.post("/space/reclaim")
    def web_reclaim():
        try:
            result = reclaim_space(
                get_db(),
                app.config["DB_PATH"],
                request.form.get("max_pages", ""),
                gate=maintenance_gate,
            )
        except UseCaseError as exc:
            _flash(exc.message, "error")
        else:
            if result["nothing_to_reclaim"]:
                _flash(
                    "本步执行时 PRAGMA freelist_count=0，没有空闲页可回收，"
                    "主库大小未变化（缩小 0 字节）。可先多次执行扩缩容计划或“重置样例”制造删除页。",
                    "ok",
                )
            else:
                _flash(
                    f"回收一步完成：执行时有 {result['freelist_before']} 个空闲页，"
                    f"本步上限 {result['max_pages']} 页，实际回收空闲页 "
                    f"{result['pages_reclaimed']} 个；主库 {result['bytes_before']} → "
                    f"{result['bytes_after']} 字节，"
                    f"★主库实际缩小 {result['bytes_shrunk']} 字节"
                    f"（{result['bytes_shrunk_human']}）★。"
                    "可以继续下一步，也可以先去做交接/执行副本计划。",
                    "ok",
                )
        return redirect_back("space-panel")

    @app.post("/space/reorganize")
    def web_reorganize():
        try:
            result = reorganize_space(
                get_db(),
                app.config["DB_PATH"],
                request.form.get("confirm"),
                gate=maintenance_gate,
                drain_timeout=app.config["DRAIN_TIMEOUT"],
            )
        except UseCaseError as exc:
            _flash(exc.message, "error")
        else:
            _flash(
                f"一次性整理完成：auto_vacuum 已转为 INCREMENTAL（模式 "
                f"{result['auto_vacuum_before']}→{result['auto_vacuum_after']}），"
                f"主库实际缩小 {result['bytes_shrunk']} 字节"
                f"（{result['bytes_shrunk_human']}）。现在可以按页数上限分步回收了。",
                "ok",
            )
        return redirect_back("space-panel")

    # ------------------------------------------------------------------
    # JSON API（供脚本 / 自动化实测使用）
    # ------------------------------------------------------------------

    @app.get("/api/health")
    def api_health():
        return jsonify(ok=True)

    @app.get("/api/state")
    def api_state():
        return jsonify(ok=True, state=_full_snapshot())

    def _api_call(fn, *args, **kwargs):
        try:
            return jsonify(ok=True, result=fn(get_db(), *args, **kwargs))
        except UseCaseError as exc:
            return (
                jsonify(
                    ok=False,
                    error={"code": exc.code, "message": exc.message, **exc.extra},
                ),
                exc.status,
            )

    @app.post("/api/handover")
    def api_handover():
        body = request.get_json(silent=True) or {}
        return _api_call(handover, body.get("pod_uid", ""), body.get("target_rs_id", ""))

    @app.post("/api/rs/<rs_id>/desired")
    def api_set_desired(rs_id: str):
        body = request.get_json(silent=True) or {}
        return _api_call(set_desired, rs_id, body.get("desired"))

    @app.post("/api/plans")
    def api_generate_plan():
        body = request.get_json(silent=True) or {}
        return _api_call(generate_plan, body.get("rs_id", ""))

    @app.post("/api/plans/<int:plan_id>/execute")
    def api_execute_plan(plan_id: int):
        return _api_call(execute_plan, plan_id)

    @app.post("/api/drill/conflict")
    def api_conflict():
        body = request.get_json(silent=True) or {}
        return _api_call(create_conflict_rs, body.get("kind", ""))

    @app.post("/api/drill/remove/<rs_id>")
    def api_remove_drill(rs_id: str):
        return _api_call(remove_drill_rs, rs_id)

    @app.post("/api/reset")
    def api_reset():
        reset_to_seed(get_db())
        return jsonify(ok=True)

    @app.get("/api/space")
    def api_space():
        db = get_db()
        return jsonify(
            ok=True,
            space=collect_space_info(app.config["DB_PATH"], db),
            ops=recent_ops(db, limit=10),
            last_reorganize=last_reorganize_state(db),
            maintenance=maintenance_gate.status(),
        )

    @app.post("/api/space/reclaim")
    def api_reclaim():
        body = request.get_json(silent=True) or {}
        return _api_call(
            reclaim_space,
            app.config["DB_PATH"],
            body.get("max_pages", body.get("pages")),
            maintenance_gate,
        )

    @app.post("/api/space/reorganize")
    def api_reorganize():
        body = request.get_json(silent=True) or {}
        # JSON 用 confirm:true；也兼容 {"confirm":"yes"}。
        confirm = body.get("confirm", body.get("confirmed", False))
        try:
            result = reorganize_space(
                get_db(),
                app.config["DB_PATH"],
                confirm,
                gate=maintenance_gate,
                drain_timeout=app.config["DRAIN_TIMEOUT"],
            )
        except UseCaseError as exc:
            return (
                jsonify(
                    ok=False,
                    error={"code": exc.code, "message": exc.message, **exc.extra},
                ),
                exc.status,
            )
        return jsonify(ok=True, result=result)

    @app.errorhandler(sqlite3.OperationalError)
    def _sqlite_busy(err: sqlite3.OperationalError):
        """整理持锁超过 busy_timeout 时，给值班员可重试的友好响应而不是 500。"""
        message = f"数据库暂时繁忙或空间不足：{err}。请稍后刷新/重试；已提交数据不受影响。"
        if request.path.startswith("/api/"):
            return (
                jsonify(
                    ok=False,
                    error={"code": "db_busy", "message": message, "retryable": True},
                ),
                503,
            )
        _flash(message, "error")
        return redirect(url_for("index") + "#space-panel")

    @app.errorhandler(404)
    def not_found(err):  # noqa: ANN001
        if request.path.startswith("/api/"):
            return jsonify(ok=False, error={"code": "not_found", "message": "接口不存在"}), 404
        return redirect(url_for("index"))

    # 模板辅助
    @app.template_filter("status_cn")
    def status_cn(status: str) -> str:
        return {"pending": "待执行", "executed": "已执行", "returned": "已退回"}.get(status, status)

    @app.template_filter("human_size")
    def human_size_filter(num: Any) -> str:
        return human_bytes(num)

    return app


def _flash(message: str, category: str) -> None:
    from flask import flash

    flash(message, category)
