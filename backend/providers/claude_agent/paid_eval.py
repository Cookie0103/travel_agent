"""付费评测批次的时段与故障停止条件，不记录内容或凭据。"""

from contextvars import ContextVar
from datetime import UTC, datetime, timedelta
from pathlib import Path

from backend.limits import ProbeError, deepseek_peak_at
from backend.profile import current
from backend.providers.claude_agent.ledger import append_line, read_jsonl

AUTH_STATUS = frozenset({401, 402, 403})
PEAK_PAUSE = "paid_peak_pause"
PROVIDER_PAUSE = "paid_provider_auth_or_balance_5"
RESUMABLE_PAUSES = frozenset({PEAK_PAUSE, PROVIDER_PAUSE})
PROVIDER_RESUME_FIELDS = {
    "resume_after_provider_pause",
    "stage",
    "planned",
    "auth_failures",
    "at_utc",
}


class PaidStage:
    def __init__(self, stage: str, trials: int, path: Path) -> None:
        if not stage or trials < 1:
            raise ValueError("付费阶段需要有效编号和计划试验数")
        self.stage, self.trials, self.path = stage, trials, path.resolve()
        self.auth_streak = 0
        self.completed: set[str] = set()
        self.failed: set[str] = set()
        self.paused = False
        self.log_failed = False
        self.auxiliary_infra: str | None = None
        for row in read_jsonl(self.path):
            if not isinstance(row, dict):
                raise ValueError("付费阶段记录损坏")
            if row.keys() == {"http_status"}:
                status = row["http_status"]
                if status is not None and (type(status) is not int or not 100 <= status <= 599):
                    raise ValueError("付费阶段 HTTP 状态损坏")
                self.auth_streak = self.auth_streak + 1 if status in AUTH_STATUS else 0
            elif row.keys() == PROVIDER_RESUME_FIELDS:
                if (
                    not isinstance(row["resume_after_provider_pause"], str)
                    or not row["resume_after_provider_pause"].strip()
                    or not isinstance(row["stage"], str)
                    or not row["stage"]
                    or type(row["planned"]) is not int
                    or row["planned"] < 1
                    or (row["stage"] == stage and row["planned"] != trials)
                    or type(row["auth_failures"]) is not int
                    or row["auth_failures"] != self.auth_streak
                    or self.auth_streak < 5
                    or not isinstance(row["at_utc"], str)
                    or datetime.fromisoformat(row["at_utc"]).utcoffset() != timedelta(0)
                ):
                    raise ValueError("付费阶段供应商恢复记录损坏或与原阶段不一致")
                self.auth_streak = 0
            elif (
                row.keys()
                not in ({"stage", "planned", "trial"}, {"stage", "planned", "trial", "infra"})
                or not isinstance(row["stage"], str)
                or type(row["planned"]) is not int
                or not isinstance(row["trial"], str)
                or ("infra" in row and type(row["infra"]) is not bool)
            ):
                raise ValueError("付费阶段试验记录损坏")
            elif row["stage"] == stage:
                if row["planned"] != trials:
                    raise ValueError("续跑时付费阶段计划试验数必须一致")
                if "infra" not in row:
                    raise ValueError("旧版付费阶段记录缺少已完成数，重跑须使用新的状态路径")
                self.completed.add(row["trial"])
                if row["infra"]:
                    self.failed.add(row["trial"])

    def stopped(self) -> str | None:
        if self.log_failed:
            return "paid_state_unavailable"
        if self.auth_streak >= 5:
            return PROVIDER_PAUSE
        if len(self.failed) >= 3 and len(self.failed) * 10 > len(self.completed):
            return f"paid_infra_limit:{len(self.failed)}/{len(self.completed)}"
        if self.paused:
            return PEAK_PAUSE
        return None

    def trial_start(self, now: datetime) -> str | None:
        # 覆盖上游进程的 DNS/TLS/请求期限，再留出启动与回收余量。
        bounded_end = now + timedelta(seconds=current().request_worst_case + 5)
        return self.stopped() or (
            PEAK_PAUSE if deepseek_peak_at(now) or deepseek_peak_at(bounded_end) else None
        )

    def require_request(self, now: datetime) -> None:
        stop = self.trial_start(now)
        if stop == PEAK_PAUSE:
            self.paused = True
        if stop:
            raise ProbeError("blocked", "付费评测已暂停或达到停止条件")

    def note_http(self, status: int | None) -> None:
        self._append({"http_status": status})
        self.auth_streak = self.auth_streak + 1 if status in AUTH_STATUS else 0

    def resume_after_provider_pause(self, run_name: str) -> None:
        """仅由已核对同一运行的续跑入口调用，保留全部原始记录。"""
        if not run_name.strip():
            raise ValueError("供应商恢复必须记录原运行编号")
        if self.stopped() != PROVIDER_PAUSE:
            raise ValueError("当前状态未达到连续五次余额或鉴权失败")
        self._append(
            {
                "resume_after_provider_pause": run_name,
                "stage": self.stage,
                "planned": self.trials,
                "auth_failures": self.auth_streak,
                "at_utc": datetime.now(UTC).isoformat(),
            }
        )
        self.auth_streak = 0

    def note_trial(self, identity: str, *, infra: bool) -> None:
        if identity not in self.completed:
            self._append(
                {"stage": self.stage, "planned": self.trials, "trial": identity, "infra": infra}
            )
            self.completed.add(identity)
            if infra:
                self.failed.add(identity)

    def _append(self, row: dict[str, object]) -> None:
        try:
            append_line(self.path, row)
        except OSError:
            self.log_failed = True
            raise ProbeError("blocked", "无法保存付费阶段记录") from None


active_paid_stage: ContextVar[PaidStage | None] = ContextVar("active_paid_stage", default=None)
