"""按同一个用户轮联结供应商收件与服务端暂存，只输出计数。"""

import hashlib
import json
import os
from collections import Counter
from collections.abc import Mapping, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.domain.execution import RuntimeEvent


def delivery_counts(
    requests: Sequence[Mapping[str, object]], events: Sequence[RuntimeEvent]
) -> dict[str, dict[str, int]]:
    counts: dict[str, dict[str, int]] = {}
    for request in requests:
        receipt = request.get("feedback_received")
        if not isinstance(receipt, dict):
            continue
        for signal, timestamp in receipt.items():
            accepted = datetime.fromisoformat(timestamp)
            attempts = {
                e.tool_call_id
                for e in events
                if e.tool_name == "stage_plan_change"
                and e.kind == "tool_started"
                and e.occurred_at > accepted
                and e.tool_call_id is not None
            }
            committed = {
                e.business_result.draft_id
                for e in events
                if e.kind == "tool_finished"
                and e.tool_call_id in attempts
                and e.business_result is not None
                and e.business_result.kind == "draft_staged"
            }
            previous = {
                e.business_result.draft_id
                for e in events
                if e.occurred_at <= accepted
                and e.business_result is not None
                and e.business_result.kind == "draft_staged"
            }
            counts[signal] = {
                "delivered": 1,
                "restage_attempted": int(bool(attempts)),
                "restage_succeeded": int(bool(committed)),
                "restage_different_id": int(bool(previous and committed - previous)),
            }
    return counts


def trial_deliveries(turns: Sequence[dict[str, dict[str, int]]]) -> dict[str, dict[str, int]]:
    counts: dict[str, Counter[str]] = {}
    for turn in turns:
        for signal, fields in turn.items():
            counts.setdefault(signal, Counter()).update(fields)
    return {signal: dict(fields) for signal, fields in counts.items()}


class BlindDeliveryCounts:
    """仅持久化按类别/信号累加的总数。写结果行中断后用其字节校验恢复。"""

    def __init__(self, directory: Path) -> None:
        self.log = directory / "trials.jsonl"
        self.total = directory / "feedback-counts.json"
        self.pending = directory / "feedback-counts.pending.json"

    def write(self, path: Path, data: object) -> None:
        tmp = path.with_suffix(".tmp")
        with tmp.open("w", encoding="utf-8") as out:
            json.dump(data, out, ensure_ascii=False)
            out.flush()
            os.fsync(out.fileno())
        tmp.replace(path)

    def prepare(self, category: str, receipt: dict[str, Any], encoded: str) -> None:
        if self.pending.exists():
            raise ValueError("上一条盲测汇总尚未对账")
        totals = json.loads(self.total.read_bytes()) if self.total.exists() else {}
        group = totals.setdefault(
            category, {"trials": 0, "expected_turns": 0, "observed_turns": 0, "signals": {}}
        )
        group["trials"] += 1
        for k in ("observed_turns", "expected_turns"):
            group[k] += receipt[k]
        group["signals"] = trial_deliveries([group["signals"], receipt["signals"]])
        # 与主结果日志的文本换行约定一致；只临时保留校验和与字节位置。
        raw = encoded.replace("\n", os.linesep).encode()
        self.write(
            self.pending,
            {
                "offset": self.log.stat().st_size if self.log.exists() else 0,
                "length": len(raw),
                "hash": hashlib.sha256(raw).hexdigest(),
                "totals": totals,
            },
        )

    def recover(self) -> None:
        if not self.pending.is_file():
            return
        journal = json.loads(self.pending.read_bytes())
        if self.log.exists():
            with self.log.open("rb") as log:
                log.seek(journal["offset"])
                raw = log.read(journal["length"])
            if hashlib.sha256(raw).hexdigest() == journal["hash"]:
                self.write(self.total, journal["totals"])
        self.pending.unlink()
