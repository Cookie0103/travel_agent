"""将脱敏探针报告写入独立运行目录，标准输出仍是报告 JSON。"""

import json
import sys
from pathlib import Path
from tempfile import mkdtemp


def write_probe_report(root: Path, probe: str, report: dict[str, object]) -> None:
    parent = root / ".cache/live-probes"
    parent.mkdir(parents=True, exist_ok=True)
    directory = Path(mkdtemp(dir=parent, prefix=f"{probe}-"))
    target = directory / "report.json"
    pending = directory / "report.tmp"
    pending.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    pending.replace(target)
    print(target, file=sys.stderr)
    print(json.dumps(report, ensure_ascii=False))
