"""单进程内的“整理维护态 + 在途写入计数”闸门。

部署形态由 Dockerfile/compose 固定为 ``gunicorn --workers 1 --threads 4``，
因此一个进程内的 :class:`MaintenanceGate` 就足以协调所有 Web 线程：

- 普通写入请求在 ``before_request`` 里 :meth:`enter_writer`，请求结束时
  :meth:`leave_writer`；
- 一次性整理（VACUUM）开始时 :meth:`begin_maintenance`：先把模式置为
  ``maintenance``，**新的写入立刻被 503 退回**（提示稍后重试），随后等待
  已经受理、正在执行的写入计数归零（“让已受理的写入结束”）；
- GET/HEAD/OPTIONS 不计数也不被拦截，整理期间仍可查询（SQLite 锁等待由
  ``busy_timeout`` 兜住，极端情况下页面给出“稍后刷新”的友好提示）；
- 整理结束必须在 ``finally`` 里 :meth:`end_maintenance`。

多 worker 部署时这个进程内闸门不能跨进程协调——本演练固定单 worker，
该限制已在 docs/SPACE_DELIVERY.md 与 README 中说明。
"""

from __future__ import annotations

import threading
import time
from typing import Any


class DrainTimeout(RuntimeError):
    """等待在途写入结束超时。"""


class MaintenanceAlreadyActive(RuntimeError):
    """已有一个整理流程处于维护态（防止两个 VACUUM 并发）。"""


class MaintenanceGate:
    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._active_writers = 0
        self._mode = "normal"  # normal | maintenance
        self.message = ""
        self.started_at: float | None = None

    # ------------------------------------------------------------------
    # 普通写入请求计数
    # ------------------------------------------------------------------
    def enter_writer(self) -> bool:
        """尝试登记一个普通写入。维护态下返回 False（调用方应退回 503）。"""
        with self._cond:
            if self._mode != "normal":
                return False
            self._active_writers += 1
            return True

    def leave_writer(self) -> None:
        with self._cond:
            self._active_writers = max(0, self._active_writers - 1)
            if self._active_writers == 0:
                self._cond.notify_all()

    # ------------------------------------------------------------------
    # 整理维护态
    # ------------------------------------------------------------------
    def begin_maintenance(self, message: str, drain_timeout: float = 30.0) -> None:
        """关闭写入大门并等待在途写入结束。

        超时则恢复 normal 并抛 :class:`DrainTimeout`，调用方不得开始 VACUUM。
        """
        deadline = time.monotonic() + max(0.0, drain_timeout)
        with self._cond:
            if self._mode == "maintenance":
                raise MaintenanceAlreadyActive("已有一个空间整理流程在执行。")
            self._mode = "maintenance"
            self.message = message
            self.started_at = time.time()
            while self._active_writers > 0:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    # 等不到在途写入结束：撤销维护态，让新写入恢复，本次整理放弃。
                    self._mode = "normal"
                    self.message = ""
                    self.started_at = None
                    self._cond.notify_all()
                    raise DrainTimeout(
                        f"仍有 {self._active_writers} 个已受理写入未结束，"
                        "等待排空超时；本次整理未开始，请稍后重试。"
                    )
                self._cond.wait(timeout=min(0.2, remaining))

    def end_maintenance(self) -> None:
        with self._cond:
            self._mode = "normal"
            self.message = ""
            self.started_at = None
            self._cond.notify_all()

    @property
    def mode(self) -> str:
        with self._cond:
            return self._mode

    def is_maintenance(self) -> bool:
        return self.mode == "maintenance"

    def status(self) -> dict[str, Any]:
        with self._cond:
            return {
                "mode": self._mode,
                "maintenance": self._mode == "maintenance",
                "active_writers": self._active_writers,
                "message": self.message,
            }
