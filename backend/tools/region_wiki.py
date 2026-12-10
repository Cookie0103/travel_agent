"""按确定的地区别名读取仓库内的旅行 Wiki，供 Agent 询问目的地。"""

from hashlib import sha256
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field

from backend.tools.contracts import ToolResult


class RegionSearchInput(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)
    region: str = Field(min_length=1, max_length=40, description="日本旅行地区，例如东北地方")


WIKI = Path(__file__).resolve().parents[2] / "data" / "wiki"
REGIONS = {
    "tohoku": ("东北", "東北"),
    "kanto": ("关东", "関東", "關東"),
    "shikoku": ("四国", "四國"),
    "kansai": ("关西", "関西", "關西", "近畿"),
}


def region_result(arguments: RegionSearchInput) -> ToolResult:
    name = arguments.region.casefold().removeprefix("日本的").removeprefix("日本").strip()
    name = name.removesuffix("地区").removesuffix("地區").removesuffix("地方").strip()
    for slug, aliases in REGIONS.items():
        if name not in (slug, *aliases):
            continue
        # 只从登记的页面读取，用户输入不会成为文件路径。页面正文经普通资料围栏交给模型。
        try:
            page = (WIKI / f"{slug}.md").read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return ToolResult(
                {}, code="unavailable", suggestion="地区 Wiki 读取失败，请询问具体城市。"
            )
        return ToolResult(
            {
                "region": aliases[0],
                "page": page,
                "source_ref": f"https://www.japan.travel/en/destinations/{slug}/",
                "content_version": sha256(page.encode()).hexdigest(),
            },
            data_mode="snapshot",
        )
    return ToolResult(
        {}, empty=True, data_mode="snapshot", warnings=("地区 Wiki 暂未收录，请用户提供具体城市。",)
    )
