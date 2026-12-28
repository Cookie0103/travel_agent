"""只在隔离评测库启用 Skill 消融与只读候选覆盖。"""

import hashlib
from pathlib import Path
from typing import Annotated, Literal, get_args

from pydantic import BaseModel, ConfigDict, Field, StrictBool, TypeAdapter

from backend.adapters.evaluation_faults import is_eval_database
from backend.domain.commitments import APPROVED, VisitStep
from backend.domain.draft_feedback import FeedbackSignal
from backend.domain.edit_recovery import Program
from backend.domain.tool_facts import (
    EXPERIMENTAL_SKILLS,
    EvaluationSkillName,
    ExperimentSkillName,
    SkillName,
)
from backend.domain.visit_policy import VisitProgram
from backend.tools.dispatch import Dispatch
from backend.tools.intake import Intake
from backend.tools.lookup_program import LookupProgram
from backend.tools.order_scope import APPROVED_SCOPES
from backend.tools.party_recovery import Action
from backend.tools.party_recovery import version as party_version
from backend.tools.stay_terms import StayTerms, verify_terms

SkillVariant = Literal["full", "no_skills"]
type SkillPlacement = Literal["layered", "all_inline", "model_load"]
BUILTIN_SKILLS = Path(__file__).resolve().parent / "skills"


INTAKE_VERSION = "3284a05fd0847f46903900b7b47851d152d06338c9a56339c0dcbe5ce7338b0f"
AUDIENCE_VERSION = "fab53819fd2bbf653655bac4f01800ccea864f45e13a61f67ae11815dda4a729"
RELIABILITY_VERSION = "b8a909485c38d9b1e8d5c7564813a9da38b36824d455c4f26e6e0cd80efa30fe"
DISPATCH_VERSION = "23485a8a3c3876db96d9216a13c5dcd57e20e4c302d69510e2ea008a4f53d666"
VISIT_VERSION = "c7b87a245748204fc59e0ee30980d98d998ced9c32580fef3957039eb31d8775"
PARTY_VERSION = "9e75738460c584ef72039ac83eb3cb8a79df1356825c4b5faa848cfd281057ec"
EDIT_VERSION = "1db73c543c7709f097dd92d5f68dae4dc7fb3b65c4a81cff36c0069f33f19654"
REVIEWED_RECHECK = ("locks", "context", "bookings")
REVIEWED_SHORTCUT = "f0a80184189a499721d4f769c57556ddd573b9a8dfa18396f4fa3674760e3c7d"


class SkillConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)
    variant: SkillVariant = "full"
    disabled: SkillName | None = None
    directory: Path | None = None
    placement: SkillPlacement = "layered"
    record_reflection: bool = False
    repair_intent: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    record_decisions: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    allow_turn_pause: bool = False
    pause_after_update: bool = False
    pause_reminder: str | None = Field(default=None, max_length=650)

    revision_link: StrictBool = Field(default=False, exclude_if=lambda value: not value)
    intake: Intake | None = Field(default=None, exclude_if=lambda v: v is None)
    dispatch: Dispatch | None = Field(default=None, exclude_if=lambda v: v is None)
    visit_program: VisitProgram | None = Field(default=None, exclude_if=lambda v: v is None)
    lookup_program: LookupProgram | None = Field(default=None, exclude_if=lambda v: v is None)
    visit_steps: tuple[VisitStep, ...] = Field(default=(), exclude_if=lambda v: not v)
    party_actions: tuple[Action, ...] = Field(default=(), exclude_if=lambda v: not v)
    edit_recovery: Program | None = Field(default=None, exclude_if=lambda v: v is None)
    stay_window: bool = False
    scoped_preview: bool = False
    evidence_preview: StrictBool | Literal["delta"] = Field(
        default=False, exclude_if=lambda flag: not flag
    )
    recheck: tuple[str, ...] = Field(default=(), exclude_if=lambda actions: not actions)
    order_scope: str | None = Field(default=None, max_length=1200, exclude_if=lambda v: v is None)
    shortcut_sha256: str | None = None
    date_terms: StayTerms | None = None
    empty_after: int | None = Field(default=None, strict=True, ge=2, le=20)

    def only_stream(self) -> bool:
        return self == SkillConfig(
            allow_turn_pause=True,
            pause_after_update=True,
            stay_window=True,
            scoped_preview=self.scoped_preview,
            evidence_preview=self.evidence_preview,
            recheck=self.recheck,
            order_scope=self.order_scope,
            date_terms=self.date_terms,
            shortcut_sha256=self.shortcut_sha256,
            empty_after=self.empty_after,
        )

    def only_pause(self) -> bool:
        return self == SkillConfig(
            allow_turn_pause=True,
            pause_after_update=self.pause_after_update,
            pause_reminder=self.pause_reminder,
        )

    def authorize(self, *, evaluation: bool, dsn: str) -> None:
        if self == SkillConfig():
            return
        if not evaluation or not is_eval_database(dsn):
            raise ValueError("Skill 变体和候选目录只允许专用本地评测库")
        if self.repair_intent:
            if self != SkillConfig(repair_intent=True):
                base = self.model_copy(update={"repair_intent": False})
                # 展示对象分离只允许作为原冻结配置的单一扩展。
                if base.dispatch and base.versions().get("dispatch") == AUDIENCE_VERSION:
                    parent = base.dispatch.model_copy(update={"party": None})
                    base = base.model_copy(update={"dispatch": parent})
                if not base.dispatch or base.versions().get("dispatch") != DISPATCH_VERSION:
                    raise ValueError("意图修复只允许单独在临时评测库启用或配合已冻结的跨轮策略")
                base.authorize(evaluation=evaluation, dsn=dsn)
            return
        if self.record_decisions:
            if self != SkillConfig(record_decisions=True):
                raise ValueError("初稿采集不得混用其他评测配置")
            return
        if self.revision_link:
            if (
                self != SkillConfig(revision_link=True, party_actions=self.party_actions)
                or party_version(self.party_actions) != PARTY_VERSION
            ):
                raise ValueError("仅允许已冻结的同轮版本接续与同行补写")
            return
        if self.intake is not None:
            if self != SkillConfig(intake=self.intake) or self.intake.version() != INTAKE_VERSION:
                raise ValueError("仅允许独立冻结的请求补全程序")
            return
        if self.dispatch is not None:
            if self.visit_program is None or self.versions().get("dispatch") not in (
                DISPATCH_VERSION,
                RELIABILITY_VERSION,
            ):
                raise ValueError("未冻结的跨轮执行策略")
            self.model_copy(update={"dispatch": None}).authorize(evaluation=evaluation, dsn=dsn)
            return
        if self.visit_program is not None or self.lookup_program is not None:
            if (
                self.visit_program is None
                or self.lookup_program != LookupProgram("probe", "repeat")
                or self.versions().get("visits") != VISIT_VERSION
                or self.visit_steps
                or not self.party_actions
            ):
                raise ValueError("未冻结的恢复程序或策略冲突")
            # 其余实验参数仍受上一版白名单约束。
            self.model_copy(update={"visit_program": None, "lookup_program": None}).authorize(
                evaluation=evaluation, dsn=dsn
            )
            return
        if self.party_actions or self.visit_steps:
            if self.visit_steps and self.visit_steps != APPROVED:
                raise ValueError("未审查的必去地点恢复步骤")
            if (
                self
                != SkillConfig(
                    edit_recovery=self.edit_recovery,
                    party_actions=self.party_actions,
                    visit_steps=self.visit_steps,
                )
                or self.versions().get("edit_recovery") != EDIT_VERSION
                or self.versions().get("party") != PARTY_VERSION
            ):
                raise ValueError("只允许冻结的同行恢复与局改组合")
            return
        if self.edit_recovery is not None and self != SkillConfig(edit_recovery=self.edit_recovery):
            raise ValueError("局部改程候选不得混用其他实验配置")
        if self.shortcut_sha256 is not None and (
            self.shortcut_sha256 != REVIEWED_SHORTCUT or not self.only_stream()
        ):
            raise ValueError("未审查的变更转移")
        if self.recheck and (self.recheck != REVIEWED_RECHECK or self.evidence_preview != "delta"):
            raise ValueError("仅允许已审查的只读差异复核组合")
        if self.evidence_preview and (
            not self.only_stream() or not self.scoped_preview or self.shortcut_sha256
        ):
            raise ValueError("原话证据仅用于隔离的只读日期预览")
        if self.order_scope is not None and (
            not self.scoped_preview
            or not self.only_stream()
            or hashlib.sha256(self.order_scope.encode()).hexdigest() not in APPROVED_SCOPES
        ):
            raise ValueError("仅隔离预览可使用审核过的订单词表")
        if self.date_terms is not None:
            verify_terms(self.date_terms)
        if (
            self.stay_window
            or self.scoped_preview
            or self.empty_after is not None
            or self.date_terms is not None
        ) and not self.only_stream():
            raise ValueError("变更实验不可混用其它实验配置")
        if self.pause_after_update and not self.allow_turn_pause:
            raise ValueError("需要先启用实验暂停工具")
        if self.pause_reminder is not None and (
            not self.pause_after_update
            or hashlib.sha256(self.pause_reminder.encode()).hexdigest()
            != "a3b8f93f8a8dfe5ced4b403266c11093750a681a63516bc263d528f53a881350"
        ):
            raise ValueError("仅允许已审核的实验催办提示")
        if self.variant == "no_skills" and (self.disabled or self.directory):
            raise ValueError("关闭全部 Skill 时不能再指定单个关闭项或候选目录")
        if self.placement != "layered" and (
            self.variant != "full" or self.disabled is not None or self.directory is not None
        ):
            raise ValueError("Skill 放置对照不可与候选目录或其他消融混用")
        if self.directory is not None and not self.directory.is_dir():
            raise ValueError("Skill 候选目录不存在")

    def enabled(self, name: EvaluationSkillName) -> bool:
        if name in EXPERIMENTAL_SKILLS:
            return name in self.candidate_names()
        return self.variant != "no_skills" and self.disabled != name

    def candidate_names(self) -> tuple[ExperimentSkillName, ...]:
        if self.variant != "full" or self.directory is None:
            return ()
        return tuple(
            name for name in EXPERIMENTAL_SKILLS if (self.directory / (name + ".md")).is_file()
        )

    def candidate_trigger(self, name: ExperimentSkillName) -> str:
        first_line = self.path(name).read_text(encoding="utf-8").partition("\n")[0]
        return first_line.removeprefix("触发：")[:200]

    def path(self, name: EvaluationSkillName) -> Path:
        filename = name + ".md"
        if self.directory is not None:
            root = self.directory.resolve()
            candidate = root / filename
            if candidate.is_symlink() or candidate.exists():
                target = candidate.resolve()
                if target.parent != root or not target.is_file():
                    raise ValueError("Skill 候选必须是该目录内的文本文件")
                return target
        if name in EXPERIMENTAL_SKILLS:
            raise ValueError("评测候选 Skill 文件不存在")
        return BUILTIN_SKILLS / filename

    def feedback_path(
        self, filename: Literal["feedback.json", "phase3-targets.json"] = "feedback.json"
    ) -> Path | None:
        if self.directory is None:
            return None
        path = self.directory / filename
        if path.is_symlink():
            raise ValueError("提示清单必须是候选目录中的普通文件")
        return path if path.is_file() else None

    def feedback_hints(self) -> dict[str, str] | None:
        path = self.feedback_path()
        if path is None:
            return None
        parsed = TypeAdapter(
            dict[FeedbackSignal, Annotated[str, Field(min_length=1, max_length=120)]]
        ).validate_json(path.read_bytes())
        return {str(signal): value for signal, value in parsed.items()}

    def versions(self) -> dict[str, str]:
        if self.repair_intent:
            source = Path(__file__).with_name("intent_repair.py")
            base = self.model_copy(update={"repair_intent": False})
            return {
                **base.versions(),
                "repair_intent": hashlib.sha256(source.read_bytes()).hexdigest(),
            }
        if self.revision_link:
            return {
                "party": party_version(self.party_actions),
                "revision_link": hashlib.sha256(
                    b"request/flow:revision_stale:initial:v1"
                ).hexdigest(),
            }
        if self.intake:
            return {"intake": self.intake.version()}
        if self.edit_recovery is not None:
            return {
                **(
                    {"visits": hashlib.sha256("|".join(self.visit_steps).encode()).hexdigest()}
                    if self.visit_steps
                    else {}
                ),
                **(
                    {
                        "visits": hashlib.sha256(
                            self.visit_program.model_dump_json().encode()
                        ).hexdigest()
                    }
                    if self.visit_program
                    else {}
                ),
                **(
                    {
                        "lookup": hashlib.sha256(
                            TypeAdapter(LookupProgram).dump_json(self.lookup_program)
                        ).hexdigest()
                    }
                    if self.lookup_program
                    else {}
                ),
                **(
                    {
                        "dispatch": hashlib.sha256(
                            self.dispatch.model_dump_json().encode()
                        ).hexdigest()
                    }
                    if self.dispatch
                    else {}
                ),
                **({"party": party_version(self.party_actions)} if self.party_actions else {}),
                "edit_recovery": hashlib.sha256(
                    self.edit_recovery.model_dump_json().encode()
                ).hexdigest(),
            }
        if self.directory is None:
            return {}
        names = (*get_args(SkillName), *self.candidate_names())
        hashes = {
            name: hashlib.sha256(self.path(name).read_bytes()).hexdigest()
            for name in names
            if self.enabled(name)
        }
        versions: dict[str, str] = dict(hashes)
        if path := self.feedback_path():
            self.feedback_hints()
            versions["feedback"] = hashlib.sha256(path.read_bytes()).hexdigest()
        if path := self.feedback_path("phase3-targets.json"):
            versions["phase3-targets"] = hashlib.sha256(path.read_bytes()).hexdigest()
        return versions
