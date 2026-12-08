"""同一真实草稿在 B1 只存本机观察，在 B2 的工具结果带事实和候选提示。"""

import json
from pathlib import Path

import pytest
from sqlalchemy import URL

from backend.agent.fixture_runtime import FixtureRuntime
from backend.domain.draft_feedback import FeedbackFrame, feedback_facts
from backend.domain.execution import RunContext
from backend.tools.contracts import ToolResult
from backend.tools.skill_config import SkillConfig
from backend.tools.travel import TravelToolExecutor
from eval.core.database import DatabaseEvaluation
from eval.v3.cases import ROOT
from eval.v3.phase2_split import frozen_cases
from eval.v3.run import TrialConfig, run_all
from tests.integration.eval.test_eval_v3_smoke import in_eval_db
from tests.integration.eval.test_p2v2_solvability import CallTool
from tests.integration.eval.test_p2v2_weak_agent import WeakAgent


class ObserveTools(WeakAgent):
    async def turn(
        self, executor: TravelToolExecutor, context: RunContext, prompt: str, call: CallTool
    ) -> str:
        async def observe(name: str, args: dict[str, object]) -> ToolResult:
            result = await call(name, args)
            if name == "stage_plan_change":
                self.evidence["staged"] = result.payload()
                assert "draft_feedback" not in result.payload(include_skills=False)
            return result

        return await super().turn(executor, context, prompt, observe)


@pytest.mark.parametrize("variant", ("B1", "facts-only", "scope-first", "b2"))
def test_stage_feedback_through_real_tool(
    variant: str, postgres_url: URL, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    case = next(c for c in frozen_cases("reflection") if c.case_id == "rf-main-03-a")
    agent = ObserveTools(case, True, behavior="thin_plan")
    monkeypatch.setattr(FixtureRuntime, "execute", agent.handler())
    skills = (
        SkillConfig(record_reflection=True)
        if variant == "B1"
        else SkillConfig(directory=ROOT / "docs/phase2/evolution/p2v2" / variant)
    )
    config = TrialConfig(
        False,
        False,
        tmp_path,
        {
            "profile": "offline",
            "git_sha": "integration",
            "run_name": variant,
            "trial_group": "feedback",
        },
        skills=skills,
    )

    async def exercise(business: DatabaseEvaluation) -> None:
        rows: list[dict[str, object]] = []
        assert await run_all(business, [case], 1, config, max_cny=None, on_row=rows.append) is None
        assert not agent.errors, agent.errors
        assert rows[0]["infra_error"] is None, rows[0]["infra_error"]
        data = agent.evidence["staged"]
        assert isinstance(data, dict)
        if variant == "B1":
            assert "draft_feedback" not in data
            records = json.loads(
                (tmp_path / "feedback-frames" / f"{case.case_id}-1.json").read_bytes()
            )
            staged = [r for r in records if r["staged"]]
            assert staged and all(r["staged"]["content"]["items"] for r in staged)
            assert any(
                "day_too_sparse" in feedback_facts(FeedbackFrame.model_validate(r["frame"]))
                for r in staged
            )
        else:
            assert "day_too_sparse" in data["draft_feedback"]["todos"]
            assert "day_below_minimum" in data["draft_feedback"]["todos"]
            if variant == "facts-only":
                assert "hints" not in data["draft_feedback"]
            else:
                hints = skills.feedback_hints()
                assert (
                    hints
                    and data["draft_feedback"]["hints"]["day_below_minimum"]
                    == hints["day_below_minimum"]
                )
            assert not (tmp_path / "feedback-frames").exists()

    in_eval_db(postgres_url, exercise)
