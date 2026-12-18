"""显式选择的开发用补充快照。默认导入和在线目录均不引用这个数据版本。"""

import csv
import hashlib
import io
import json
from pathlib import Path
from typing import Any

from backend.domain.catalog import Place, Source

FOLDER = Path(__file__).resolve().parent / "supplements" / "osaka-tourism-v1"
MANIFEST_HASH = "99bcb8ea859d16456efb42a2b2e6252c4ad1f6eb8cb8736afeba63345d1a1ac6"
SOURCE = (
    "https://data.bodik.jp/dataset/270008_tourism/resource/abe57732-c0c1-4e97-ae6f-9e6d30ec82bb"
)
RAW_HASH = "360b38bf6986e21407faf4a1e8d9159182aa3f5c4a52769d1b377259cb53dbf3"
_GROUPS = {
    "museum": (47, 60, 61, 187, 201, 435, 477, 796, 821, 822, 824, 828, 834, 838, 916, 947),
    "garden": (132, 825),
    "park": (138, 143, 186, 507, 726, 727, 778, 781, 826, 934, 961),
    "viewpoint": (146, 147),
    "attraction": (133, 148, 149, 425, 486, 718, 751, 766, 767, 806, 809, 850),
    "aquarium": (155,),
    "zoo": (827,),
}


def extract(raw: bytes) -> list[dict[str, Any]]:
    """原编号与日期固定。提取同一版本，不在应用中联网。"""
    if hashlib.sha256(raw).hexdigest() != RAW_HASH:
        raise ValueError("大阪府观光设施原文件版本不符")
    rows = {r["ID"]: r for r in csv.DictReader(io.StringIO(raw.decode("utf-8-sig")))}
    result = []
    for category, numbers in _GROUPS.items():
        for number in numbers:
            key = f"OSAKA{number:07}"
            row = rows[key]
            addr = row["所在地_連結表記"]
            lat, lon = float(row["緯度"]), float(row["経度"])
            if (
                "大阪市" not in addr
                or "東大阪市" in addr
                or not (34.59 < lat < 34.78 and 135.37 < lon < 135.62)
            ):
                raise ValueError(f"位置需核对 {key}")
            result.append(
                dict(id=key, name=row["名称"].strip(), lat=lat, lon=lon, category=category)
            )
    return result


def supplement() -> list[Place]:
    raw_manifest = (FOLDER / "manifest.json").read_bytes()
    manifest = json.loads(raw_manifest)
    base = FOLDER.parents[1] / "snapshots" / "manifest.json"
    if (
        hashlib.sha256(raw_manifest).hexdigest() != MANIFEST_HASH
        or manifest["base_manifest_sha256"] != hashlib.sha256(base.read_bytes()).hexdigest()
    ):
        raise ValueError("目录基础版本不符")
    raw = (FOLDER / "places.json").read_bytes()
    version = hashlib.sha256(raw).hexdigest()
    if version != manifest["sha256"] or manifest["csv_sha256"] != RAW_HASH:
        raise ValueError("大阪补充快照校验失败")
    source = Source.model_validate(
        dict(
            provider="osaka_prefecture",
            source_ref=SOURCE,
            content_version=version,
            retrieved_at=manifest["retrieved_at"],
            license="CC BY 4.0",
            license_url="https://creativecommons.org/licenses/by/4.0/",
            attribution="大阪府「観光施設一覧」より抽出・分類",
        )
    )
    entries = [
        Place(
            place_id="osaka-pref:" + r["id"],
            city="大阪",
            name=r["name"],
            latitude=r["lat"],
            longitude=r["lon"],
            coordinate_kind="source_point",
            category=r["category"],
            source=source,
            field_sources=dict(
                name=SOURCE, coordinates=SOURCE, category="curation:osaka-tourism-v1"
            ),
        )
        for r in json.loads(raw)
    ]
    if len({p.place_id for p in entries}) != sum(map(len, _GROUPS.values())) or len(entries) != len(
        {p.name for p in entries}
    ):
        raise ValueError("大阪地点有缺失或重复")
    return entries
