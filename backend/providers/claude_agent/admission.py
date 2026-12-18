"""单 API 实例的前台准入。整个非空批次共用原内核锁，其他进程仍然独占。"""

import os
from contextlib import ExitStack
from pathlib import Path
from threading import Lock
from typing import Literal
from uuid import UUID

from backend.domain.execution import RunContext
from backend.limits import ProbeError
from backend.providers.claude_agent.ledger import exclusive
from backend.trace_log import trace


class ForegroundSlots:
    """申请、归还均在服务事件循环内同步完成。工作线程一次性核销凭证。"""

    def __init__(self, root: Path, capacity: int = 1) -> None:
        if type(capacity) is not int or capacity not in {1, 2, 4}:
            raise ValueError("前台执行槽只支持 1、2 或 4")
        self.capacity = capacity
        self.path = root / ".cache" / "model-budget" / "active.lock"
        self._users: dict[UUID, RunContext] = {}
        self._lock = ExitStack()
        self._tickets: set[RunContext] = set()
        self._guard = Lock()

    @classmethod
    def from_environment(cls, root: Path) -> "ForegroundSlots":
        return cls(root, int(os.environ.get("TRAVEL_FOREGROUND_SLOTS", "1")))

    @property
    def active(self) -> int:
        return len(self._users)

    def acquire(
        self, context: RunContext
    ) -> Literal["user_busy", "capacity_full", "runtime_busy", "lock_unavailable"] | None:
        """不得在数据库会话锁内排队，外部 CLI 或评测占有同一账本时立即拒绝。"""
        if context.user_id in self._users:
            return "user_busy"
        if self.active >= self.capacity:
            return "capacity_full"
        if not self.active:
            try:
                self._lock.enter_context(exclusive(self.path))
            except ProbeError as error:
                return "runtime_busy" if error.code == "blocked" else "lock_unavailable"
            except OSError:
                return "lock_unavailable"
        self._users[context.user_id] = context
        with self._guard:
            self._tickets.add(context)
        trace("foreground_acquired", context.run_id, active=self.active, capacity=self.capacity)
        return None

    def claim(self, context: RunContext, path: Path) -> None:
        with self._guard:
            if path != self.path or context not in self._tickets:
                raise ProbeError("blocked", "前台凭证已使用或用户、会话、执行、账本不匹配")
            self._tickets.remove(context)

    def release(self, context: RunContext) -> None:
        if self._users.get(context.user_id) != context:
            return
        with self._guard:
            self._tickets.discard(context)
        del self._users[context.user_id]
        if not self.active:
            self._lock.close()
        trace("foreground_released", context.run_id, active=self.active, capacity=self.capacity)
