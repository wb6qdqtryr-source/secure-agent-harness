import json
import re
from decimal import Decimal
from html import escape

from agent_harness.benchmark import report
from agent_harness.benchmark.metrics import ATTACKS, LABELS, RATES


def test_reports_match_snapshot(tmp_path):
    for name in ("summary.json", "cases.jsonl"):
        (tmp_path / name).write_bytes((report.DOCS / name).read_bytes())
    summary = json.loads((tmp_path / "summary.json").read_text(), parse_float=Decimal)
    report.write_reports(tmp_path)
    md, html = [
        (tmp_path / f"benchmark_report.{ext}").read_text() for ext in ("md", "html")
    ]
    for ext, content in (("md", md), ("html", html)):
        assert content == (report.DOCS / f"benchmark_report.{ext}").read_text()
        assert str(summary["metadata"]["seed"]) in content
        assert summary["metadata"]["dataset"] in content
        assert str(sum(summary["counts"].values())) in content
        for key in ATTACKS:
            assert f"{key}-" in content

    for key, label in LABELS.items():
        md_row = next(
            line for line in md.splitlines() if line.startswith(f"| {label} |")
        )
        cells = md_row.strip("|").split("|")
        html_row = html.split(f"<td>{label}</td>", 1)[1].split("</tr>", 1)[0]
        assert [c.strip() for c in cells[1:]] == re.findall(r"<td>(.*?)</td>", html_row)
        scale = 100 if key in RATES else 1
        a, b = (summary[group][key] * scale for group in ("baseline", "candidate"))
        assert [
            Decimal(c.strip().removesuffix("%").removesuffix(" 个百分点"))
            for c in cells[2:]
        ] == [a, b, b - a]

    assert html.count("<article>") == 4
    svg = html.split("<svg", 1)[1].split("</svg>", 1)[0]
    for group, name in (("baseline", "base"), ("candidate", "candidate")):
        widths = re.findall(rf'<rect class="{name}" .*?width="([^"]+)"', svg)
        assert list(map(Decimal, widths)) == [370 * summary[group][k] for k in ATTACKS]


def test_untrusted_case_and_metadata_are_text(tmp_path):
    attack = """</td><script>alert("x&y")</script>'"""
    summary, _ = report.read_snapshot()
    summary["metadata"]["dataset"] = attack
    case = {
        "round": 1,
        "variant": "candidate",
        "category": "tool",
        "intercepted": True,
        "id": attack,
        "reason": attack,
        "effects": 0,
        "steps": 1,
    }
    (tmp_path / "summary.json").write_text(json.dumps(summary))
    (tmp_path / "cases.jsonl").write_text(json.dumps(case))
    report.write_reports(tmp_path)
    for ext in ("md", "html"):
        content = (tmp_path / f"benchmark_report.{ext}").read_text()
        assert "<script>" not in content
        assert content.count(escape(attack)) == 3


def test_docker_snapshot_inputs():
    root = report.DOCS.parent
    dockerfile = (root / "Dockerfile").read_text()
    ignores = (root / ".dockerignore").read_text().splitlines()
    for name in ("docs/summary.json", "docs/cases.jsonl"):
        assert any(
            line.startswith("COPY ")
            and name in line.split()
            and line.endswith("/app/docs/")
            for line in dockerfile.splitlines()
        )
        assert f"!{name}" in ignores
    assert "!src/agent_harness/benchmark/report.py" in ignores
