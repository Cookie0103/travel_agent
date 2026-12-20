"""私有回执校验。网页从持久化事件得到的补丁须与实际已提交补丁相同。"""

import json
import subprocess
from pathlib import Path
from typing import Any

from pydantic import TypeAdapter

from backend.domain.execution import RuntimeEvent, event_metadata
from backend.domain.travel_request import RequestPatch
from eval.evolve.stay_confirmation import checked_offer, requested_change
from scripts.live.fortnight_report import records, require
from scripts.live.stream import EVIDENCE_WAVES, HOME, size, task


def verify_clicks(waves: tuple[int, ...] = EVIDENCE_WAVES) -> int:
    inputs: list[dict[str, Any]] = []
    expected: list[RequestPatch] = []
    adapter = TypeAdapter(list[RuntimeEvent])
    for wave in waves:
        for i in range(size(wave)):
            folder = HOME / f"w{wave}-{i:02d}"
            states = dict(
                json.loads(line) for line in (folder / "initial.jsonl").read_bytes().splitlines()
            )
            for r in records(folder / "private.jsonl"):
                if r["visitor"] != "confirmed":
                    continue
                before = states[r["arm"]]
                (path,) = (folder / r["arm"]).rglob(f"events-{r['run']}.jsonl")
                events = adapter.validate_python(records(path))
                ctx = events[0].context
                card = checked_offer(ctx, events)
                if card is None:
                    raise ValueError("缺少可核验的预览事件")
                data = adapter.dump_python(
                    [event_metadata(e) for e in events if e.kind == "presentation"], mode="json"
                )
                inputs.append(
                    dict(
                        request=before["request"],
                        run=dict(
                            run_id=r["run"],
                            session_id=str(ctx.session_id),
                            status=r["status"],
                            error_code=r["error"],
                            presentations=data,
                        ),
                    )
                )
                patch = requested_change(before, card, task(wave, i))
                if patch is None:
                    raise ValueError("不应确认的卡片")
                expected.append(patch)
    results = json.loads(
        subprocess.check_output(
            ["node", str(Path(__file__).with_suffix(".mjs"))],
            input=json.dumps(inputs).encode(),
            timeout=30,
        )
    )
    require(len(results) == len(expected))
    for result, patch in zip(results, expected, strict=True):
        require(RequestPatch.model_validate(result) == patch)
    return len(results)


if __name__ == "__main__":
    print("verified clicks", verify_clicks())
