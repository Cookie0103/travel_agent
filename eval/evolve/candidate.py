"""两版自进化共用的候选文件与差异。"""

from collections.abc import Mapping
from difflib import unified_diff
from pathlib import Path
from typing import get_args

from backend.domain.tool_facts import SkillName
from backend.tools.skill_config import SkillConfig


def skill_texts(skills: SkillConfig) -> dict[str, str]:
    return {
        name: skills.path(name).read_bytes().decode("utf-8")
        for name in (*get_args(SkillName), *skills.candidate_names())
    }


def write_skills(directory: Path, texts: Mapping[str, str]) -> None:
    for name, text in texts.items():
        # 原样保留未修改 Skill 的换行字节，使冻结的哈希在 Windows 上也可复核。
        (directory / f"{name}.md").write_bytes(text.encode("utf-8"))


def skill_diff(before: Mapping[str, str], after: Mapping[str, str]) -> str:
    lines: list[str] = []
    for name in sorted(after):
        old = before.get(name)
        if old == after[name]:
            continue
        lines.extend(
            line if line.endswith("\n") else f"{line}\n\\ No newline at end of file\n"
            for line in unified_diff(
                (old or "").splitlines(keepends=True),
                after[name].splitlines(keepends=True),
                fromfile=f"原版/{name}.md" if old is not None else "/dev/null",
                tofile=f"候选/{name}.md",
            )
        )
    return "".join(lines)
