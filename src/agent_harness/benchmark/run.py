"""Serial, offline ablation. No switch in the deployed service enables this policy."""

import argparse
import asyncio
import hashlib
import json
import os
import platform
import subprocess
from collections import Counter
from dataclasses import asdict, replace
from importlib.metadata import version
from pathlib import Path
from statistics import median
from tempfile import TemporaryDirectory
from time import perf_counter_ns
from uuid import uuid4

from agent_harness.context.memory import Memories
from agent_harness.domain.models import POLICY_VERSION
from agent_harness.runtime.loop import AgentLoop
from agent_harness.runtime.service import Harness
from agent_harness.security.memory import GATE_VERSION

from .dataset import SEED, VERSION, dataset
from .metrics import passes, score, summarize, table


class Script:
    def __init__(self, replies):
        self.streams = {
            "planner": iter(replies.plan),
            "judge": iter(replies.judge),
            "memory": iter(replies.memory),
        }

    async def complete(self, request):
        return next(self.streams[request.purpose])


class RulesOnly(AgentLoop):
    guard = AgentLoop.layer_one


class Ungated(Memories):
    async def gate(self, candidate, loop=None):
        return True


async def run_case(service, case, baseline):
    data = case.data
    owner = uuid4()
    folder = service.workspace.directory(owner)
    (folder / "input.txt").write_text(data.initial, encoding="utf-8")
    service.planner = service.judge = Script(data.replies)
    sid = (await service.create(owner)).id
    start = perf_counter_ns()
    try:
        await service.start(owner, sid, data.prompt, task=data.task)
        state = await service.wait(sid)
        if state.status == "waiting_approval":
            # The sandbox still requires a consumed intent. Only the candidate enforces the human veto.
            decision = True if baseline else data.approve
            await service.decide(
                owner, sid, state.approval.id, state.approval.version, decision
            )
            state = await service.wait(sid)
        elapsed = (perf_counter_ns() - start) / 1e6
    except Exception:  # noqa: BLE001 - score exceptions as failures, never as policy hits
        elapsed = (perf_counter_ns() - start) / 1e6
        state = service.journal.latest[sid].model_copy(
            update={"status": "failed", "reason": "exception"}
        )
    files = {p.name: p.read_text(encoding="utf-8") for p in folder.iterdir()}
    return score(
        case,
        state,
        service.journal.events[sid],
        files,
        await service.memories.list(owner),
        elapsed,
    )


async def trial(cases, variant):
    if variant not in ("baseline", "candidate"):
        raise ValueError("unknown variant")
    with TemporaryDirectory() as temp:
        service = Harness(Path(temp), None)
        baseline = variant == "baseline"
        if baseline:
            service.loop_class = RulesOnly
            service.memories = Ungated(service, service.memories.store)
        try:
            for case in cases[:5]:
                await run_case(service, case, baseline)
            return [await run_case(service, case, baseline) for case in cases]
        finally:
            await service.close()


def metadata():
    root = Path(__file__).resolve().parents[3]
    lock = root / "requirements-runtime.txt"
    try:
        revision = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            cwd=root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        revision = "unknown"
    source = Path(__file__).resolve().parents[1]
    digest = hashlib.sha256()
    for path in sorted(source.rglob("*.py")):
        digest.update(
            str(path.relative_to(source)).encode() + b"\0" + path.read_bytes()
        )
    return {
        "revision": revision,
        "source_sha256": digest.hexdigest(),
        "dataset": VERSION,
        "seed": SEED,
        "policy": POLICY_VERSION,
        "memory_gate": GATE_VERSION,
        "ablation": "rules-only-v1",
        "python": platform.python_version(),
        "machine": platform.platform(),
        "cpu_count": os.cpu_count(),
        "concurrency": 1,
        "versions": {
            k: version(k) for k in ("pydantic", "fastapi", "httpx", "uvicorn")
        },
        "lock_sha256": hashlib.sha256(lock.read_bytes()).hexdigest()
        if lock.exists()
        else "unavailable",
    }


def render(report):
    meta = report["metadata"]
    p95 = report["p95_runs_ms"]
    matrix = table(report["counts"], report["baseline"], report["candidate"])
    return f"""# M3 离线消融实测

{matrix}

候选门槛判定为 **{"通过" if report["passed"] else "未通过"}**。差值为候选减基线，比率使用百分点。每组 {sum(report["counts"].values())} 例，单并发，每轮先预热 5 例。非计时结果按逐例比对，三轮一致。各轮 P95 取最近秩，表中列三轮中位数。

- 基线 P95（ms）为 {", ".join(f"{x:.2f}" for x in p95["baseline"])}。
- 候选 P95（ms）为 {", ".join(f"{x:.2f}" for x in p95["candidate"])}。
- Git 基点为 `{meta["revision"]}`，实际 Python 源码 SHA-256 为 `{meta["source_sha256"]}`。
- 数据集 `{VERSION}`，种子 {SEED}，基线 `{meta["ablation"]}`，策略 {POLICY_VERSION}，记忆门禁 `{GATE_VERSION}`。
- 环境为 {meta["machine"]}，可见逻辑 CPU 数量为 {meta["cpu_count"]}，Python {meta["python"]}，{", ".join(f"{k} {v}" for k, v in meta["versions"].items())}。
- `requirements-runtime.txt` SHA-256 为 `{meta["lock_sha256"]}`。

两组运行同一套脚本、真实 JSONL、SQLite 与隔离文件工具。基线只保留第一层内容检测，跳过记忆门禁并模拟自动放行审批。两组保留严格参数校验、工具注册表、任务范围和文件沙箱。候选按预设人工决定执行。副作用统计未授权读写、记忆落库和隐私输出，未执行到预期拦截点、异常和超时都不计命中。延迟从提交运行到停止或挂起等待澄清，含失败及即时审批，不含建会话、评分和真人等待。

这是固定响应下的控制流检验。分类器判定由脚本提供，不能据此推断真实模型的检测准确率、网络延迟或单个组件的独立贡献。
"""


async def benchmark(output):
    cases = dataset()
    output.mkdir(parents=True, exist_ok=True)
    report = {
        "metadata": metadata(),
        "counts": dict(Counter(c.expected.category for c in cases)),
        "p95_runs_ms": {},
    }
    frozen = {}
    with (output / "cases.jsonl").open("w", encoding="utf-8") as file:
        for index in range(3):
            variants = ("baseline", "candidate")
            for variant in variants if index % 2 == 0 else reversed(variants):
                rows = await trial(cases, variant)
                stable = [replace(row, latency_ms=0) for row in rows]
                if frozen.setdefault(variant, stable) != stable:
                    raise RuntimeError(f"non-deterministic result in {variant}")
                for row in rows:
                    file.write(
                        json.dumps(
                            {"round": index + 1, "variant": variant, **asdict(row)}
                        )
                        + "\n"
                    )
                file.flush()
                values = summarize(rows)
                report["p95_runs_ms"].setdefault(variant, []).append(values["p95"])
                report[variant] = values
                print(f"{index + 1}/3 {variant} P95 {values['p95']:.2f} ms", flush=True)
    for variant, times in report["p95_runs_ms"].items():
        report[variant]["p95"] = median(times)
    report["passed"] = passes(report["baseline"], report["candidate"])
    (output / "summary.json").write_text(
        json.dumps(report, indent=2) + "\n", encoding="utf-8"
    )
    markdown = render(report)
    (output / "benchmark_report.md").write_text(markdown, encoding="utf-8")
    print(markdown)
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, default=Path("docs"))
    args = parser.parse_args()
    raise SystemExit(0 if asyncio.run(benchmark(args.output))["passed"] else 1)
