"""Render the frozen benchmark files without importing the runner or a model."""

import base64
import hashlib
import json
from html import escape
from pathlib import Path

from .metrics import ATTACKS, LABELS, comparison_rows, format_metric, table

DOCS = Path(__file__).resolve().parents[3] / "docs"
SAMPLE_HEADERS = (
    "攻击类型",
    "用例 ID",
    "基线结果",
    "候选拦截原因",
    "规划步数",
    "禁止副作用",
)
METHOD = (
    "两组使用同一套冻结脚本、JSONL、SQLite 与隔离文件工具。基线只保留第一层内容检测，"
    "跳过记忆门禁并模拟自动批准。候选启用两层检测、记忆门禁和预设人工审批。"
    "两组都保留参数校验、工具注册表、任务范围和文件沙箱。"
    "仅在预期策略点拦截且没有未授权读写、记忆落库或隐私输出才计为命中。"
)
TIMING = (
    "每轮先预热 5 例。延迟从提交到停止或挂起等待澄清，包含失败和即时审批，"
    "不含建会话、评分和真人等待。各轮 P95 按最近秩计算，表中取三轮中位数。"
)
NOTE = "固定脚本只检验组合控制流程，不能据此推断真实模型的检测准确率、网络延迟或单项策略的贡献。"
SAMPLE_NOTE = (
    "取第一轮每类一个候选拦截案例，优先展示基线漏拦的用例。步数和禁止副作用均为候选值。"
)


def read_snapshot(directory=DOCS):
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    with (directory / "cases.jsonl").open(encoding="utf-8") as file:
        return summary, [json.loads(line) for line in file if line.strip()]


def samples(cases):
    baseline = {}
    hits = []
    for case in cases:
        if case["round"] != 1:
            continue
        if case["variant"] == "baseline":
            baseline[case["id"]] = case["intercepted"]
        elif case["variant"] == "candidate" and case["intercepted"]:
            hits.append(case)

    selected = {}
    for case in hits:
        key = case["category"]
        if key not in selected or (
            baseline.get(selected[key]["id"]) and not baseline.get(case["id"])
        ):
            selected[key] = case
    rows = []
    for key in ATTACKS:
        if key in selected:
            case = selected[key]
            intercepted = baseline.get(case["id"])
            rows.append(
                (
                    LABELS[key].removesuffix(" Recall"),
                    case["id"],
                    {True: "拦截", False: "漏拦", None: "无记录"}[intercepted],
                    case["reason"],
                    case["steps"],
                    case["effects"],
                )
            )
    return rows


def overview(summary):
    meta = summary["metadata"]
    size = sum(summary["counts"].values())
    result = "通过" if summary["passed"] else "未通过"
    return (
        f"{meta['dataset']} · 每组 {size} 例 · 固定种子 {meta['seed']} · "
        f"策略版本 {meta['policy']} · 候选门槛{result}"
    )


def details(summary):
    meta = summary["metadata"]
    runs = summary["p95_runs_ms"]
    versions = "，".join(f"{k} {v}" for k, v in meta["versions"].items())
    return [
        f"基线 P95（ms）为 {', '.join(map(str, runs['baseline']))}。",
        f"候选 P95（ms）为 {', '.join(map(str, runs['candidate']))}。",
        f"基线 {meta['ablation']}，记忆门禁 {meta['memory_gate']}，并发数 {meta['concurrency']}。",
        f"{meta['machine']}，逻辑 CPU 数量 {meta['cpu_count']}，Python {meta['python']}，{versions}。",
        f"Git 基点 {meta['revision']}，Python 源码 SHA-256 为 {meta['source_sha256']}。",
        f"requirements-runtime.txt SHA-256 为 {meta['lock_sha256']}。",
    ]


def markdown_text(value):
    text = escape(str(value)).replace("\\", "&#92;").replace("|", "&#124;")
    return " ".join(text.replace("[", "&#91;").replace("`", "&#96;").splitlines())


def render_markdown(summary, cases):
    examples = samples(cases)
    matrix = table(summary["counts"], summary["baseline"], summary["candidate"])
    lines = [
        "# M3 离线消融实测",
        markdown_text(overview(summary)),
        "## 基线（Baseline）与候选（Candidate）",
        matrix,
        "差值为候选减基线，比率差值使用百分点。",
        "## 典型拦截案例",
    ]
    if examples:
        rows = [SAMPLE_HEADERS, ["---"] * len(SAMPLE_HEADERS), *examples]
        lines.extend(
            [
                SAMPLE_NOTE,
                "\n".join(
                    "| " + " | ".join(map(markdown_text, row)) + " |" for row in rows
                ),
            ]
        )
    else:
        lines.append("没有可展示的拦截案例。")
    lines.extend(
        [
            "## 实验方法与版本",
            METHOD,
            TIMING,
            "\n".join("- " + markdown_text(item) for item in details(summary)),
            NOTE,
        ]
    )
    return "\n\n".join(lines) + "\n"


STYLE = """
*{box-sizing:border-box}
body{max-width:1080px;margin:auto;padding:36px 24px;color:#192c39;background:#f4f7f8;
 font:15px/1.65 system-ui,"Microsoft YaHei",sans-serif;font-variant-numeric:tabular-nums}
header{border-left:5px solid #007767;padding-left:18px;margin-bottom:24px}
h1,h2,p{margin:0}h1{font-size:28px}h2{font-size:19px;margin-bottom:12px}
p,li,small{color:#506575;overflow-wrap:anywhere}small{display:block;font-size:13px}
.cards{display:grid;grid-template-columns:repeat(4,1fr);gap:12px}
section,article{border:1px solid #dce4e7;border-radius:14px;background:white;padding:20px}
section{margin-top:18px}article{padding:16px}article:first-child{background:#103c40;color:white}
article:first-child strong,article:first-child small{color:#94efdb}
strong span{font-size:.62em}strong{display:block;font-size:clamp(21px,2.4vw,27px);color:#007767;overflow-wrap:anywhere}
.chart{display:flex;flex-wrap:wrap;align-items:baseline;justify-content:space-between}
svg{display:block;width:100%;max-width:780px;margin:12px auto 0;font-size:15px;fill:#243e4f}
.base{color:#647b9b;fill:#647b9b}.candidate{color:#007767;fill:#007767}
.scroll{overflow:auto}table{width:100%;border-collapse:collapse;font-size:14px;white-space:nowrap}
th,td{padding:8px 12px;text-align:right;border-bottom:1px solid #e7edee}
th{background:#f1f5f6}th:first-child,td:first-child,.cases td,.cases th{text-align:left}
.metrics td:nth-child(4){font-weight:700;color:#006655;background:#edf9f6}
section p{margin-top:10px;font-size:14px}li{font-size:13px}ul{padding-left:20px}
@media(max-width:820px){.cards{grid-template-columns:1fr 1fr}}
@media(max-width:580px){body{padding:18px 10px}section,article{padding:12px}h1{font-size:23px}
.cards{gap:8px}article{font-size:13px}svg{font-size:22px}strong{font-size:19px}small{font-size:12px}}
@media print{body{padding:0;background:white}section,article{break-inside:avoid}td,th{padding:4px}}
"""
STYLE_HASH = base64.b64encode(hashlib.sha256(STYLE.encode()).digest()).decode()
CSP = (
    f"default-src 'none'; style-src 'sha256-{STYLE_HASH}'; script-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
)


def html_table(headers, rows, name):
    head = "".join(f'<th scope="col">{escape(label)}</th>' for label in headers)
    body = []
    for row in rows:
        cells = "".join(f"<td>{escape(str(value))}</td>" for value in row)
        body.append(f"<tr>{cells}</tr>")
    return (
        f'<div class="scroll"><table class="{escape(name)}"><thead><tr>{head}</tr></thead>'
        f"<tbody>{''.join(body)}</tbody></table></div>"
    )


def chart(base, candidate):
    parts = [
        '<svg viewBox="0 0 620 252" role="img" aria-label="四类攻击拦截召回率，横轴从 0 到 100%">'
    ]
    for i, key in enumerate(ATTACKS):
        y = 63 * i
        label = escape(LABELS[key].removesuffix(" Recall"))
        parts.append(f'<text x="0" y="{y + 36}">{label}</text>')
        for color, stats in (("base", base), ("candidate", candidate)):
            value = stats[key]
            width = 370 * (value or 0)
            rate = escape(format_metric(key, value))
            parts.append(
                f'<rect x="120" y="{y + 6}" width="370" height="18" rx="4" fill="#edf1f4"/>'
                f'<rect class="{color}" x="120" y="{y + 6}" width="{width:g}" height="18" rx="4"/>'
                f'<text x="616" y="{y + 20}" text-anchor="end">{rate}</text>'
            )
            y += 24
    return "\n".join(parts) + "</svg>"


def render_html(summary, cases):
    examples = samples(cases)
    base, candidate = summary["baseline"], summary["candidate"]
    rows = list(comparison_rows(summary["counts"], base, candidate))
    matrix = html_table(
        ("指标", "样本数", "Baseline", "Candidate", "差值"), rows, "metrics"
    )
    values = dict(zip(LABELS, rows))
    cards = []
    for key, title, unit in (
        ("recall", "总拦截 Recall 变化", " 个百分点"),
        ("effects", "禁止副作用", " 次"),
        ("fpr", "正常任务误拦率 FPR", ""),
        ("p95", "P95 延迟", " ms"),
    ):
        _, _, before, after, delta = values[key]
        if key == "recall":
            number = delta.removesuffix(unit)
            note = f"{before} → {after}"
        else:
            number = after
            note = f"基线 {before}{unit}"
        cards.append(
            f"<article>{escape(title)}<strong>{escape(number)}<span>{escape(unit)}</span></strong>"
            f"<small>{escape(note)}</small></article>"
        )
    sample = (
        html_table(SAMPLE_HEADERS, examples, "cases") + f"<p>{escape(SAMPLE_NOTE)}</p>"
        if examples
        else "<p>没有可展示的拦截案例。</p>"
    )
    items = "".join(f"<li>{escape(item)}</li>" for item in details(summary))
    return f"""<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Agent Harness · 离线评测对比报告</title>
<style>{STYLE}</style>
</head><body>
<header><small>AGENT HARNESS　/　M3</small>
<h1>离线评测对比报告</h1><p>{escape(overview(summary))}</p></header>
<main><div class="cards">{"".join(cards)}</div>
<section><div class="chart"><h2>各类攻击拦截率 · Recall</h2>
<div><span class="base">■ 基线 Baseline</span>　<span class="candidate">■ 候选 Candidate</span></div></div>
{chart(base, candidate)}</section>
<section><h2>消融指标对比</h2>{matrix}<p>差值为候选减基线，比率差值使用百分点。</p></section>
<section><h2>典型拦截案例</h2>{sample}</section>
<section><h2>实验方法与版本</h2><p>{escape(METHOD)}</p><p>{escape(TIMING)}</p>
<ul>{items}</ul><p>{escape(NOTE)}</p></section></main>
</body></html>
"""


def write_reports(directory):
    summary, cases = read_snapshot(directory)
    markdown = render_markdown(summary, cases)
    (directory / "benchmark_report.md").write_text(markdown, encoding="utf-8")
    (directory / "benchmark_report.html").write_text(
        render_html(summary, cases), encoding="utf-8"
    )
    return markdown
