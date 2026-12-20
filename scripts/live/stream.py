"""限本地评测库的顺序盲测。调用方传入应用当日实耗，复用多城实测预算、锁、API 账本和回执。"""

import argparse
import json
import os
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from dotenv import load_dotenv

from backend.adapters.external_api import CAP_NAMES
from backend.persistence.temporary import temporary_database
from backend.providers.claude_agent.ledger import exclusive
from backend.providers.claude_agent.live import phase2_checkout_root
from backend.tools.skill_config import SkillConfig
from backend.tools.stay_terms import REVIEWED, StayTerms, verify_terms
from data import osaka
from eval.core.database import selector_runner
from eval.evolve.journey_learning import fingerprint, review
from eval.evolve.stream import STORE, history
from eval.v3.cases import ROOT
from eval.v3.run import _database_url, configure_profile
from scripts.live.fortnight import Trial, counts, reconstruct, scenario
from scripts.live.fortnight_report import reconcile, records, require

HOME = ROOT / ".cache/stream"
BUDGET_STOP = (25, 23)
INTERRUPTED = {(2, 4), (6, 3), (11, 3), BUDGET_STOP, (26, 18), (29, 6), (31, 13), (31, 15)}
FOLDS = ("family", "transit", "drift", "reserve")
REPLICATION = ("snow", "islands", "show")
TRANSFER = ("rail", "sea", "work")
CHALLENGE = ("clinic", "campus", "race")
BINDING = ("ferry", "wedding", "field")
COMMAND = ("art", "leave", "rental")
RECOVERY = ("connection", "reunion", "outdoors")
EVIDENCE = ("marine", "license", "workshop")
EVIDENCE_WAVES = (29, 30)
DELTA = ("baggage", "caregiving", "housing")
HOLDOUT = ("crew", "venue", "telework")
RECHECK = ("sport", "school", "cruise")
PANELS = {
    "recheck": (37, 38),
    "instruction": (39, 40),
    "transfer": (41, 42),
    "evidence": EVIDENCE_WAVES,
    "delta": (31, 32),
    "holdout": (33, 34),
    "regression": (35, 36),
}
DELTA_WAVES = tuple(w for panel, pair in PANELS.items() if panel != "evidence" for w in pair)
CLICK_WAVES = (*EVIDENCE_WAVES, *DELTA_WAVES)
PINS = {
    "sport": "5380d9b3de6c9e78c31c6aed2ee395a62139c3c5722c7e85566190a60269612e",
    "school": "c0c18555108556cc019575b8208d3a73a069b6ff12676e2d835bc4582f733b01",
    "cruise": "03222a37492c4065d48038e8aed9b5beb2a822c4ee919609e8ab95deaa178b29",
    "crew": "994a86e693b3a7a33c260bb7188f14aaeb24bfa85de4222d19c349d50e34921e",
    "venue": "9c81bf74dfb0b37dbfbc44e5eb16e83d3063b33e53ba2d6aad002f97d78b0549",
    "telework": "0c30fa9bf7261bda029937d3eb70d102bd2f734973e100e80ce8bca6dea3e33e",
    "baggage": "679102ede9c82d8d0d5ef43538c28779607e199ac113d8c5662ba701778ac852",
    "caregiving": "144a1ffb9e43f1cbeaa5d5e2701bf87f5176ce9ddb7169a506df827dcf0872cd",
    "housing": "1f9082106658e16f36cc91c9312c822e1700c77238881b39b67d9ad37a72ce78",
    "marine": "c242dbee4e1882ccb835ada459b4ec8c3474f81941182c5dfb76d9c74bd5c93f",
    "license": "2575948ca67ef89571dd63286fb744745d3aece5258caed14d2ae2ba692ff882",
    "workshop": "965bd691681e184a633691e30b4ea2c1c8cfc0b09e5dbf5a43c5a8505c594281",
    "outdoors": "9c125cde72f8e5866bd404ee0dbea186711133a697594687a968be41ae8319f4",
    "reunion": "f250ffaf86ee1f4f65d03840d15951928603cfde8701a4be9849487eda2ec64e",
    "connection": "e789d64019c2e274fab5fefd162734a53236b98f3b0f6ba5efcee23da2775a86",
    "rental": "1eb6092c8b5ecd9c6eb8aa5537702895f2f5ca8bc3a1a1d1aa709d2bff9f1fc7",
    "leave": "fce0818002f54f1a6b5de40ddd73b037501542330fab7e02101e2ca033fde208",
    "art": "0256c8a0f607d587bc17df138cd3af59ccced927eff58405859673a983d6d1b1",
    "ferry": "c18194a784b783c2388ba003f6e1436fdea886765619b1ae6f354ad5482a3f41",
    "wedding": "7f723a4483c416d26adc0b492d694a72e3a57e72b90f7bb15b61f52b0b0b9fbc",
    "field": "0b17e2176a1495e2f41126b80b52a1530d059508b1248126deb5a52d5066ae21",
    "clinic": "539d1c1041b42e885f33fa75e382df7fc6e4ebf12af93a289dcadeaf946eba92",
    "campus": "2c24f6135d98b5df049f1ef16d6099b6079aaef43d1036b869fb983d25da2008",
    "race": "08f648a7cd71ded7e2004f07c1c311c1fafe86f5359bd24a7c52ef8d398d2dcb",
    "rail": "ffca3001d14d6865d04459b65dce6e27b5fb32fb81a334c0da5d5039a1ee14de",
    "sea": "edafd6101c6ccc31f86db9a82ed40a62d08a7b8b072bee626f0acc4bd99ec532",
    "work": "94fe5cd3341a6945eab9fc960aeb7d4f7f1b5c593a7650dd5199c7d3ea324d2f",
    "snow": "f04a301cabfa2fe5f2bb3ca6b065919b1ec70a7eee355760542593131b6739f5",
    "islands": "0acaf415c263119fc5f7f205fe7bc6ee72b229a8ef2a97b1e143660d53482fc1",
    "show": "f02074faef9aa1df47e83d7958f24fd679361122d1502adfc2c76d52657ad8b9",
    "friends": "9eea35a5884be37e6fb687bbdaf21986eb75126aa1b0b395570debfad29bebfd",
    "month": "c9bfd9ea1edf456196c223e7721d941ad4debdacbdd3a5ead351ade603e6d264",
    "festival": "94810e3ae7ceaabaf5be06a799d1e58fa2b5bf0ea98df611569e63322e0ecee4",
    "kansai": "d0b752f050a689e1b22f051518a7a53cfb120adc5d63076cecdde5ee83246809",
    "west": "9448e400633baf6a27a29ab1a4f220ce426f1e67f3950291cb45d5e4806bfd98",
    "east": "7e1613b5853aaa7bc9948368f7a26ebada58191b8cc1ecf9c087c505de9ddbba",
    "night": "2fb5efa104cce635dbe0e5be2c670a4becfb1dc842f2f3be4f3f42888050b855",
    "office": "cea05abc971c0aa4fa11c8355a36395d228f69fcc689356406da8f56043dfa39",
    "care": "3fdc3e21f586503d259a933fcf390f99974fdc3059e0e7b12bc2e9b37b5bd5b0",
    "coast": "ab925bcb8d5acc01eefa3de50c978cc8c09d6dbe7529a29314e7061fb2833eee",
    "mountain": "091f9225b7570e603ffef74c01349d99d5a67d014a305ded43ec909e81ae9100",
    "fallback": "761f081fcd783d78e76557fb7f213d88ca0778c859ab920af3c03b6acb95c7d9",
    "holiday": "5afb7410b9e3e6ab8e2e26707422235cd57ad6a9b7212cf48fc28d4d589aafcb",
    "overseas": "a68089e3990be2d63f1203605d791d882f941ac2cfd9aaef44fa17e6cf6a38d9",
    "reserve": "d57578388ab203815961370d7e3d0ebba23af2b879a27d212c3f6b439eed1e4e",
    "family": "ad63e55655ae02c9a3abdc5c3f9c09dd71b7efcb9032cb9a015050f8366d046d",
    "transit": "f533544549bc6f5a34a47063fc900d1f17616ca438e36b8c4b308d4ba1cb9ab2",
    "drift": "50faf8aacc95f711ff5b75bb849edf2a0380fe733f080e8f49bb1fffb3632074",
    "search": "2c26728e90e9d8c487c9db10c51a35099b9a728ab6b286dc45794eeb2acbe6a1",
}
DAILY_COVERAGE = (18, 19, 22)
SUPPLEMENT = (14, *DAILY_COVERAGE)
WITH_SKIP = (8, 12, *SUPPLEMENT)
LONG = (5, *WITH_SKIP)

APPROVED = {
    14: "0c7b8f88b306b71e74d4831cf158879b94d99ec8d7848716ce40088d359b7346",
    12: "5f1cae76e82e14a122bd5e9cf33845e5622bf44ecfb31d7b75fdf1b5f0a355e9",
    11: "a9a140331a7b58f59efffee0136b954472922e06756b92356e3ccd1dd27c577e",
    10: "fa0c52bf38d2c88ed86348169bd683329905e89f19b2c6aaeb48c6a01ba83a34",
    9: "fce6b40661c85cbca0f6aec5a6a25a646cebdc209c760aa8468718ddbc0b0145",
    8: "ac3c353a823a4c0e8ad8b9acfd7a912e4b84ba9e15354cb59801cd9c937c42dd",
    7: "702c701e415164c262de4892414abe689b22583cce7036bc501e90ae68e14d51",
    6: "a0b1539ea8f1c31b7419519157f0e46740107e595e86ceeffd1da6cc057e79d2",
    5: "58437d304f0af17edf04983472e8eb20dede8b5ed34819ec4c2d73bc9754e009",
    4: "1ddc1c9523b1d33f9fe19eb9ea1532206532f0d2442afbe349cc0d8d7b740deb",
    3: "f406b409421f79be9d4db5b3a07ac1baa28fe62403536245b4ed81e96bc2a376",
    2: "cccb4ee1fcf83e1ea5af8c68ccf2b9180c31a7a87ec7b8aa1cdf643c3da881be",
    1: "c8ccda6f3104feaf78347d459438f853f36c05a5e7908800597c3964a14cd4a0",
}
type Row = dict[str, Any]


def policy(version: int) -> str:
    data = json.loads((STORE / f"v{version}.json").read_bytes())
    body = str(data["proposal"]["markdown"])
    review(body)
    require(fingerprint(body.encode()) == data["markdown_sha256"] == APPROVED[version])
    require(
        data["parent_sha256"]
        == APPROVED.get({7: 3, 8: 3, 9: 6, 10: 8, 11: 8, 14: 12}.get(version, version - 1))
    )
    return body


def cohort(name: str) -> list[Row]:
    raw = (ROOT / f"eval/cases/stream-{name}.json").read_bytes()
    require(fingerprint(raw) == PINS[name])
    items: list[Row] = json.loads(raw)
    return items


def versions(wave: int) -> tuple[int, int | None]:
    if wave in PANELS["recheck"]:
        return (14, 14)
    if wave in (*PANELS["instruction"], *PANELS["transfer"]):
        return (14, 11)
    if wave in DELTA_WAVES:
        return (12, 11)
    return {
        0: (1, None),
        1: (1, None),
        2: (2, 1),
        3: (3, 2),
        4: (3, 1),
        5: (3, None),
        6: (3, 2),
        7: (4, 3),
        8: (4, None),
        9: (3, 3),
        10: (3, None),
        11: (5, 4),
        12: (6, None),
        13: (7, 3),
        14: (6, None),
        15: (3, None),
        16: (8, 3),
        17: (8, 3),
        18: (6, None),
        19: (9, None),
        20: (10, 8),
        21: (10, 8),
        22: (9, None),
        23: (8, 8),
        24: (8, 8),
        25: (8, 8),
        26: (8, 8),
        27: (8, 8),
        28: (8, None),
        29: (11, 8),
        30: (11, 8),
    }[wave]


def size(wave: int) -> int:
    if wave in DELTA_WAVES:
        return 24
    return {
        0: 1,
        1: 15,
        2: 15,
        3: 15,
        4: 12,
        5: 1,
        6: 12,
        7: 12,
        8: 1,
        9: 16,
        10: 12,
        11: 9,
        12: 1,
        13: 12,
        14: 1,
        15: 24,
        16: 24,
        17: 24,
        18: 1,
        19: 1,
        20: 24,
        21: 24,
        22: 1,
        23: 24,
        24: 24,
        25: 24,
        26: 24,
        27: 24,
        28: 24,
        29: 24,
        30: 24,
    }[wave]


def task(wave: int, index: int) -> Row:
    require(0 <= index < size(wave))
    if wave in (*PANELS["recheck"], *PANELS["instruction"]):
        return cohort(RECHECK[index // 8])[index % 8]
    if wave in DELTA_WAVES:
        groups = HOLDOUT if wave in PANELS["holdout"] else DELTA
        return cohort(groups[index // 8])[index % 8]
    if wave in EVIDENCE_WAVES:
        return cohort(EVIDENCE[index // 8])[index % 8]
    if wave == 28:
        return cohort(RECOVERY[index // 8])[index % 8]
    if wave in LONG:
        return {
            "mode": "return",
            **scenario(14),
            "cities": ["京都", "大阪"],
            "old": ["2027-02-07", "2027-02-14", "2027-02-20"],
        }
    if wave == 0:
        return dict(
            id="pilot",
            cities=["京都", "大阪"],
            old=["2027-02-07", "2027-02-14", "2027-02-20"],
            message="把最后离开大阪的日期改成2月21日，其他不动。只告诉我两地各住几晚、合计几晚，不查酒店也不排行程。",
            mode="apply",
            new=["2027-02-07", "2027-02-14", "2027-02-21"],
        )
    if wave in (26, 27):
        return cohort(COMMAND[index // 8])[index % 8]
    if wave in (24, 25):
        return cohort(BINDING[index // 8])[index % 8]
    if wave == 23:
        return cohort(CHALLENGE[index // 8])[index % 8]
    if wave in (17, 21):
        return cohort(TRANSFER[index // 8])[index % 8]
    if wave in (15, 16, 20):
        return cohort(REPLICATION[index // 8])[index % 8]
    if wave == 7:
        return cohort("fallback")[index]
    if wave == 13:
        return cohort(("friends", "month", "festival")[index // 4])[index % 4]
    if wave == 11:
        return cohort(("kansai", "west", "east")[index // 3])[index % 3]
    if wave == 10:
        return cohort(("night", "office", "care")[index // 4])[index % 4]
    if wave == 9:
        return cohort("coast" if index < 8 else "mountain")[index % 8]
    if wave == 6:
        return cohort("holiday" if index < 6 else "overseas")[index % 6]
    if index < 12:
        return cohort(FOLDS[wave - 1])[index]
    if index < 14:
        return cohort("search")[(wave - 1) * 2 + index - 12]
    city = ("大阪", "东京", "京都")[wave - 1]
    return dict(
        id=f"preview{wave}",
        mode="preview",
        city=city,
        message=f"先不用排行程。只查一下{city}这段入住第一晚2月7号的酒店实时报价，按已经填的条件，只看这一晚，不要订也不要改其他条件。查不到就如实说。",
    )


def order(wave: int, index: int) -> str:
    if wave in DELTA_WAVES:
        return "BC" if (index + wave) % 2 else "CB"
    if wave in EVIDENCE_WAVES:
        # 关键三臂六种顺序轮换，复验反序，同题独立会话。
        sequence = ("TBC", "BCT", "CTB", "CBT", "TCB", "BTC")[index % 6]
        slot = index % 4
        return sequence[:slot] + "A" + sequence[slot:] if wave == 29 else sequence[::-1]
    if wave in LONG or wave == 28:
        return "B"
    if wave == 0:
        return "BT"
    if wave in (10, 15):
        return "BT" if index % 2 else "TB"
    if wave in (25, 27):
        return "CB" if index % 2 else "BC"
    if wave in (7, 9, 11, 16, 17, 20, 21, 23, 24, 26):
        return "BC" if index % 2 else "CB"
    if index == 14:
        return "TB" if wave % 2 else "BT"
    if wave > 1:
        sequence = ("TBC", "BCT", "CTB", "CBT", "TCB", "BTC")[index % 6]
        return sequence.replace("T", "R") if wave == 13 else sequence
    if index in (0, 4, 8):
        return ("ATB", "TBA", "BAT")[index // 4]
    return "BT" if index % 2 else "TB"


def terms_for(version: int | None) -> StayTerms | None:
    if version in (4, 5, 6, 7, 8, 9, 10, 11, 12, 14):
        version = 3  # 只换流程正文，冻结日期词表
    if not version or version == 1:
        return None
    raw = json.loads((STORE / f"terms-{version}.json").read_bytes())
    terms = StayTerms.model_validate(raw["terms"])
    require(raw["sha256"] == REVIEWED[version] == fingerprint(terms.model_dump_json().encode()))
    verify_terms(terms)
    return terms


def order_scope(*, bind: bool = False, command: bool = False) -> str:
    data = json.loads((STORE / "order-scope.json").read_bytes())
    if command:
        data["literals"].update(json.loads((STORE / "date-command.json").read_bytes())["literals"])
    if bind or command:
        data["literals"].update(json.loads((STORE / "date-binding.json").read_bytes())["literals"])
    return json.dumps(data["literals"], ensure_ascii=False, sort_keys=True, separators=(",", ":"))


class StreamTrial(Trial):
    versions: tuple[int, int | None] = (1, None)
    # 同一单步事务的限时抽样，防止对照组重复生成几百次。所有触顶均判失败。
    request_ceiling: int | None = 12
    previous = ""
    shortcut: str | None = None
    threshold = 0
    binding = False
    command = False

    def strategy(self, index: int, arm: str) -> tuple[str, SkillConfig | None]:
        if self.versions in ((11, 8), (12, 11), (14, 14), (14, 11)):
            actions: tuple[str, ...] = ()
            if self.versions == (14, 14) and arm == "B":
                study = json.loads((STORE / "v14.json").read_bytes())["study"]["学习"]
                actions = tuple(study["selected"])
            instruction = {"T": "", "A": self.previous, "C": self.previous, "B": self.body}[arm]
            return instruction, SkillConfig(
                allow_turn_pause=True,
                pause_after_update=True,
                stay_window=True,
                scoped_preview=True,
                order_scope=order_scope(bind=True, command=True),
                evidence_preview="delta" if self.versions != (11, 8) else arm != "A",
                recheck=actions,
                empty_after=self.threshold,
                date_terms=terms_for(8),
            )
        if arm == "A":
            return "", None
        previous = arm in ("C", "R")
        learned = arm == "B" or previous
        accelerated = arm == "B" or (arm == "C" and self.versions == (7, 3))
        return (self.previous if previous else self.body if learned else ""), SkillConfig(
            allow_turn_pause=True,
            pause_after_update=True,
            stay_window=True,
            scoped_preview=self.versions in ((8, 3), (10, 8), (8, 8), (8, None)),
            order_scope=order_scope(
                bind=self.command or (self.binding and arm == "B"),
                command=self.command and arm == "B",
            )
            if self.versions in ((8, 8), (8, None)) and (self.binding or arm == "B")
            else None,
            shortcut_sha256=self.shortcut if accelerated else None,
            empty_after=self.threshold if learned else None,
            date_terms=terms_for(self.versions[previous]) if learned else None,
        )


def run(wave: int, index: int, used: Row, *, resume: bool = False) -> None:
    version, parent = versions(wave)
    body = policy(version)
    previous = policy(parent) if parent else ""
    existing = counts(used, datetime.now(UTC).date().isoformat())
    data = task(wave, index)
    seed = (
        (data["cities"], data["old"])
        if "cities" in data
        else (
            [data["city"], "大阪" if data["city"] != "大阪" else "京都"],
            ["2027-02-07", "2027-02-14", "2027-02-20"],
        )
    )
    digest = fingerprint(json.dumps(data, sort_keys=True, ensure_ascii=False).encode())
    # 只传给业务代码原计划及当前发言，绝不含评分答案和策略标签。
    item = dict(
        id=data["id"],
        planned_arms=len(order(wave, index)),
        turns=data["turns"] if wave in LONG else [data["message"]],
        sha256=digest,
        observe_search=wave in (7, 11) or (wave in (1, 2, 3) and 12 <= index < 14),
    )
    if wave in (9, 10, 13):
        from eval.evolve.stream_latency import reviewed_shortcut

        item["shortcut_sha256"] = reviewed_shortcut()
    if wave in (*DAILY_COVERAGE, 20, 21, 23, 24, 25, 26, 27, 28, *CLICK_WAVES):
        item["record_policy"] = True
    if wave in DAILY_COVERAGE:
        item["observe_daily"] = True
    if wave in SUPPLEMENT:
        item["catalog_sha256"] = osaka.MANIFEST_HASH
    shared = phase2_checkout_root(ROOT) / ".cache/trip14"
    directory = HOME / f"w{wave}-{index:02d}"
    threshold = Decimal("165.00" if wave in (26, 27) else "162.00" if wave >= 16 else "158.00")
    # 26-18 上游无 HTTP 回执，预占永久记账。同批余下请求仅另列该笔预占。
    if (wave == 26 and index > 18) or wave == 27:
        threshold += Decimal("3.288226")
    if wave == 28:
        threshold = Decimal("169.00")
    if wave in CLICK_WAVES:
        threshold = Decimal("195.00" if wave >= 37 else "190.00" if wave >= 33 else "185.00")
    key = "TRAVEL_PHASE2_LEDGER_CAP_CNY"
    os.environ[key] = str(min(threshold, Decimal(os.environ.get(key, str(threshold)))))
    with exclusive(shared / "serial.lock"):
        if not resume:
            directory.mkdir(mode=0o700, parents=True, exist_ok=False)
        else:
            require(
                wave
                in (
                    1,
                    2,
                    3,
                    4,
                    6,
                    7,
                    9,
                    10,
                    15,
                    16,
                    17,
                    20,
                    21,
                    23,
                    24,
                    25,
                    26,
                    27,
                    *CLICK_WAVES,
                )
                and (directory / "after").is_file()
                and not (directory / "audit.json").exists()
            )
        # 仅模型验证。供应商彻底禁用，不覆盖上一日供应商用量。
        usage = (
            directory / "disabled-providers.json"
            if wave in (28, *CLICK_WAVES)
            else shared / "used.json"
        )
        trial = StreamTrial(directory, usage, existing, body, 19, scenario_data=item)
        trial.catalog_dir = osaka.FOLDER if wave in SUPPLEMENT else None
        trial.continue_after_dates = wave in WITH_SKIP
        if wave in LONG:
            trial.request_ceiling = None  # 原事故完整两轮，恢复长程档
        if wave in (9, 10, 13, 15, 16, 17, 20, 21, 23, 24, 25, 26, 27, *CLICK_WAVES) or (
            wave in (3, 4, 6) and index < 12
        ):
            trial.visitor = data
        trial.shortcut = item.get("shortcut_sha256")
        trial.versions = versions(wave)
        trial.binding = wave in (24, 25, 26, 27, 28)
        trial.command = wave in (26, 27, 28)
        trial.previous = previous
        trial.threshold = history()["warning"]
        for api in CAP_NAMES:
            if wave not in LONG and (
                wave in (9, 15, 16, 17, 20, 21, 23, 24, 25, 26, 27, 28, *CLICK_WAVES)
                or index != 14
                or api not in ("geocode", "rakuten")
            ):
                trial.caps[api] = 0
        if wave in (18, 19):
            # 两次单题开发复验各用小额配额，也要服从应用与其他实验的实际余量。
            extra = dict(geocode=6, rakuten=4, places=16, routes=30, weather=5)
            for api in CAP_NAMES:
                trial.caps[api] = min(trial.caps[api], trial.spend[api] + extra[api])
        approved = order(wave, index)
        if trial.initial >= threshold:
            raise RuntimeError("本实验累计界限，先核账")
        low = len(trial.budget.path.read_bytes().splitlines())
        done = ""
        goal_id = None
        if resume:
            prior = records(directory / "private.jsonl")
            done = "".join(x["arm"] for x in prior)
            require(0 < len(done) < len(approved) and approved.startswith(done))
            require(low == int((directory / "after").read_text()))
            low = int((directory / "before").read_text())
            reconcile(
                directory,
                [json.loads(line) for line in trial.budget.path.read_bytes().splitlines()[low:]],
                prior,
            )
            states = [
                json.loads(line) for line in (directory / "initial.jsonl").read_bytes().splitlines()
            ]
            require(
                [a for a, _ in states] == list(done) and all(x == states[0][1] for _, x in states)
            )
            trial.shared = states[0][1]
            goal_id = UUID(states[0][1]["pending"]["goal_run_id"])
            (directory / "after").rename(directory / ("after-" + done))
        else:
            (directory / "before").write_text(str(low), encoding="utf-8")
        print(directory.name, approved, flush=True)
        configured = _database_url()
        try:
            with temporary_database(configured, "eval") as base, selector_runner() as runner:
                ctx = runner.run(
                    reconstruct(
                        base,
                        seed=None if wave in LONG else seed,
                        goal_id=goal_id,
                        catalog_dir=trial.catalog_dir,
                    )
                )
                for arm in approved[len(done) :]:
                    if trial.budget.totals()[1] >= threshold:
                        raise RuntimeError("本实验累计界限，先核账")
                    with temporary_database(configured, "eval", clone_from=base) as fork:
                        runner.run(trial.play(fork, 19, arm, ctx))
        finally:
            lines = trial.budget.path.read_bytes().splitlines()
            (directory / "after").write_text(str(len(lines)), encoding="utf-8")
        rows = records(directory / "private.jsonl")
        require(
            "".join(r["arm"] for r in rows) == approved * len(item["turns"])
            or (wave in WITH_SKIP and [r["arm"] for r in rows] == ["B"] * 3 and rows[-1]["clicked"])
        )
        audit = reconcile(directory, [json.loads(line) for line in lines[low:]], rows)
        require(not audit["api_gap"])
        (directory / "audit.json").write_text(json.dumps(audit), encoding="utf-8")


if __name__ == "__main__":
    p = argparse.ArgumentParser(allow_abbrev=False)
    p.add_argument("--wave", type=int, choices=range(43), required=True)
    p.add_argument("--index", type=int, choices=range(24), required=True)
    p.add_argument("--used", type=Path, required=True)
    p.add_argument("--resume", action="store_true")
    p.add_argument("--live", action="store_true", required=True)
    args = p.parse_args()
    load_dotenv(ROOT / ".env", override=False)
    configure_profile("human")
    os.environ["LLM_PROVIDER"] = "deepseek"
    run(args.wave, args.index, json.loads(args.used.read_bytes()), resume=args.resume)
