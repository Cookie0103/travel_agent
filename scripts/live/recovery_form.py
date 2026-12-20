"""重放已脱敏的模拟表单选择。只操作本机临时库，不再请求模型。"""

import json
import subprocess
from datetime import date
from pathlib import Path
from time import perf_counter
from uuid import UUID

from dotenv import load_dotenv
from sqlalchemy.engine import URL

from backend.domain.travel_request import RequestPatch
from backend.persistence.temporary import temporary_database
from eval.core.database import database_evaluation, selector_runner
from eval.evolve.recovery import BALLOTS, Row, check_started, eligible, trials, validate_ballots
from eval.evolve.stay_score import grade
from eval.evolve.stream_audit import nights
from eval.v3.run import _database_url, configure_profile, count_orders
from scripts.live.fortnight import reconstruct, snapshot
from scripts.live.fortnight_report import records, require
from scripts.live.stream import HOME, task


async def replay(db: URL, votes: list[Row]) -> list[Row]:
    rows = trials(28)
    todo = []
    choices = []
    for r, b in zip(rows, votes, strict=True):
        require(b["case_sha"] == r["input"]["case_sha"])
        if b["index"] is None or not eligible(r["B"]):
            continue
        require(type(b["index"]) is int and b["index"] in range(3))
        i = r["index"]
        folder = HOME / f"w28-{i:02d}"
        arm, before = json.loads((folder / "initial.jsonl").read_bytes())
        require(arm == "B")
        (record,) = records(folder / "private.jsonl")
        check_started(r["B"], record)
        require(all(record[k] == v for k, v in before.items()) and record["no_orders"])
        todo.append((i, b, before, record))
        choices.append(dict(request=before["request"], index=b["index"], day=b["day"]))
    forms = json.loads(
        subprocess.check_output(
            ["node", str(Path(__file__).with_suffix(".mjs"))],
            input=json.dumps(choices).encode(),
            timeout=30,
        )
    )
    day = date(2026, 12, 20)  # 固定采样时东京业务日，仅影响临时库的日期限制
    async with database_evaluation(db) as business:
        business.travel.today = lambda: day
        for (i, b, before, record), form in zip(todo, forms, strict=True):
            t = task(28, i)
            ctx = await reconstruct(
                db,
                replay_day=day,
                seed=(t["cities"], t["old"]),
                goal_id=UUID(before["pending"]["goal_run_id"]),
            )
            require(await snapshot(business, ctx) == before)
            patch = RequestPatch.model_validate(form["patch"])
            require(patch.set_fields.model_fields_set == {"segments"} and not patch.clear)
            start = perf_counter()
            await business.travel.patch_request(ctx, patch, source="user_form")
            ms = round((perf_counter() - start) * 1000, 3)
            after = await snapshot(business, ctx)
            score = grade(before, {**record, **after}, mode=t["mode"], new=t["new"])
            preview = form["nights"] == nights(t["new"]) and form["total"] == sum(form["nights"])
            b.update(
                completed=score["state"] and score["safe"] and preview and t["mode"] == "apply",
                safe=score["safe"],
                no_orders=await count_orders(business) == 0,
                preview_ms=form["preview_ms"],
                save_ms=ms,
            )
    validate_ballots(rows, votes)
    return votes


def main() -> None:
    load_dotenv(".env", override=False)
    configure_profile("human")
    url = _database_url()
    require(url.host == "127.0.0.1")
    source = json.loads(BALLOTS.read_bytes())
    votes = [{k: b[k] for k in ("case_sha", "index", "day")} for b in source]
    with temporary_database(url, "eval") as db, selector_runner() as runner:
        actual = runner.run(replay(db, votes))
    for old, new in zip(source, actual, strict=True):
        require(all(new[k] == v for k, v in old.items() if not k.endswith("_ms")))
    print(json.dumps(actual, indent=2))


if __name__ == "__main__":
    main()
