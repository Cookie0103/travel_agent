"""并行进入真实父进程路径，替换 CLI、工作进程和供应商，保留本机代理和账本。"""

import subprocess
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Barrier
from uuid import UUID, uuid4

import pytest

from backend.domain.execution import RunContext
from backend.limits import ProbeError
from backend.providers.claude_agent import live
from backend.providers.claude_agent.admission import ForegroundSlots
from backend.providers.claude_agent.ledger import exclusive


def test_foreground_batch_with_single_use_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv("TRAVEL_FOREGROUND_SLOTS", raising=False)
    assert ForegroundSlots.from_environment(tmp_path).capacity == 1
    monkeypatch.setenv("TRAVEL_FOREGROUND_SLOTS", "3")
    with pytest.raises(ValueError):
        ForegroundSlots.from_environment(tmp_path)
    monkeypatch.setenv("TRAVEL_FOREGROUND_SLOTS", "2")
    slots = ForegroundSlots.from_environment(tmp_path)
    first, second = RunContext(uuid4()), RunContext(uuid4())
    assert slots.acquire(first) is None
    assert slots.acquire(second) is None
    slots.release(replace(first, run_id=uuid4()))
    assert slots.active == 2
    for other in (replace(first, user_id=uuid4()), replace(first, session_id=uuid4())):
        with pytest.raises(ProbeError):
            slots.claim(other, slots.path)
    with pytest.raises(ProbeError):
        slots.claim(first, tmp_path / "other.lock")

    both_started = Barrier(2)

    def worker(*args: object, **kwargs: object) -> dict[str, object]:
        payload = kwargs["payload"]
        assert isinstance(payload, dict)
        assert payload["real_data"] and payload["database_dsn"] == "fake"
        both_started.wait(timeout=5)
        return {"status": "success", "run_id": payload["run_id"]}

    monkeypatch.setenv("DEEPSEEK_API_KEY", "offline-only")
    monkeypatch.setenv("DEEPSEEK_MODEL", "deepseek-flash")
    monkeypatch.setenv("DAILY_BUDGET_CNY", "5")
    monkeypatch.setenv("DAILY_BUDGET_USD", "0")
    monkeypatch.setattr(live, "find_cli", lambda environment: tmp_path / "offline-cli")
    monkeypatch.setattr(
        live, "run_process", lambda *a, **k: subprocess.CompletedProcess([], 0, "2.1.114", "")
    )
    monkeypatch.setattr(live, "invoke_worker", worker)
    monkeypatch.setattr(live, "trace_report", lambda *a, **k: None)
    monkeypatch.setattr(live, "forward_messages", lambda *a, **k: pytest.fail("禁止联网"))

    def execute(context: RunContext) -> dict[str, object]:
        return live.run_live(
            "offline",
            context,
            tmp_path,
            provider="deepseek",
            database_dsn="fake",
            foreground=slots,
            real_data=True,
        )

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            reports = list(pool.map(execute, (first, second)))
        assert [r["run_id"] for r in reports] == [str(first.run_id), str(second.run_id)]
        assert all(r["http_attempts"] == 0 for r in reports)
        with pytest.raises(ProbeError, match="前台凭证"):
            execute(first)
        slots.release(first)
        with pytest.raises(ProbeError), exclusive(slots.path):
            pytest.fail("非空批次不能提前释放文件锁")
    finally:
        slots.release(first)
        slots.release(second)
    with exclusive(slots.path):
        assert slots.active == 0


@pytest.mark.parametrize(
    "capacity,long_first,completed,rejected,first_minute",
    [
        (1, True, (4, 0), (8, 48), (4, 0)),
        (1, False, (0, 12), (12, 36), (0, 12)),
        (2, True, (8, 1), (4, 47), (7, 1)),
        (2, False, (0, 24), (12, 24), (0, 24)),
        (4, True, (12, 15), (0, 33), (10, 15)),
        (4, False, (0, 48), (12, 0), (0, 48)),
    ],
)
def test_burst_order_can_starve_a_class(
    tmp_path: Path,
    capacity: int,
    long_first: bool,
    completed: tuple[int, int],
    rejected: tuple[int, int],
    first_minute: tuple[int, int],
) -> None:
    """虚拟时钟，12批独立用户，只交换每批同一组请求的先后。每对数字为长、短。"""
    slots = ForegroundSlots(tmp_path, capacity)
    pending: dict[RunContext, tuple[int, int]] = {}
    finished, denied, by_minute = [0, 0], [0, 0], [0, 0]
    for now in range(68):
        for context, (end, kind) in tuple(pending.items()):
            if end == now:
                slots.release(context)
                del pending[context]
                finished[kind] += 1
                by_minute[kind] += int(now <= 60)
        if now >= 60 or now % 5:
            continue
        for i in [0, 1, 2, 3, 4] if long_first else [1, 2, 3, 4, 0]:
            context = RunContext(UUID(int=1 + now + i))
            kind = int(i != 0)
            if reason := slots.acquire(context):
                assert reason == "capacity_full"
                denied[kind] += 1
            else:
                slots.claim(context, slots.path)
                pending[context] = (now + (2 if kind else 12), kind)
    assert not pending and slots.active == 0
    assert (tuple(finished), tuple(denied), tuple(by_minute)) == (completed, rejected, first_minute)
