"""W7 7.4 同题对照：ContractNet 与单 Agent 用同模型/工具/预算跑题 1，共用一份 verify.py 判分。

离线 Mock 回包驱动真实 LLMSGateway / BaseAgent / ToolSandbox / Orchestrator 链路；
结果按「离线 Mock」记录，与真实模型分开。不消耗真实 token。

用法：
    PYTHONPATH=src python -X utf8 eval/benchmarks/handoff/compare.py --task task1_raw_to_report --out <目录>
"""

from __future__ import annotations

import argparse
import csv
import json
import shutil
import subprocess
import sys
from pathlib import Path
from unittest.mock import Mock

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import Contract, ContractConstraints, OutputSpec, Task, TaskDAG
from contractnet.llm.gateway import LLMGateway
from contractnet.tools.sandbox import ToolSandbox
from contractnet.tools.schema import tool_schemas

HANDOFF = Path(__file__).resolve().parent
MODEL = "offline-mock"
BUDGET = 5000
TOOLS = ["file_read", "file_write", "list_dir", "code_run", "test_run"]
SCHEMAS = tool_schemas(TOOLS)
GOAL = (
    "读取 input/sales.csv，只保留 status == paid 的订单，先写出中间文件 "
    "artifacts/paid_rows.csv（保留表头，行顺序与原始一致），再只依据该中间文件"
    "生成汇总报告 artifacts/summary.json。两份交付物必须齐全且相互一致。"
)


class _Usage:
    prompt_tokens = 40
    completion_tokens = 20
    total_tokens = 60


class _Function:
    def __init__(self, name: str, arguments: str) -> None:
        self.name = name
        self.arguments = arguments


class _ToolCall:
    def __init__(self, call_id: str, name: str, args: dict) -> None:
        self.id = call_id
        self.type = "function"
        self.function = _Function(name, json.dumps(args, ensure_ascii=False))


class _Message:
    def __init__(self, content: str | None, tool_calls=None) -> None:
        self.content = content
        self.tool_calls = tool_calls


class _Choice:
    def __init__(self, content: str | None, tool_calls=None) -> None:
        self.message = _Message(content, tool_calls)
        self.finish_reason = "tool_calls" if tool_calls else "stop"


class _Response:
    def __init__(self, content: str | None, tool_calls=None) -> None:
        self.choices = [_Choice(content, tool_calls)]
        self.usage = _Usage()
        self.model = MODEL


class ScriptedCompletions:
    """纯函数式离线回包：仅依据 messages 推进工具链，两边共用同一实例配置。"""

    def __init__(self) -> None:
        self.calls: list[dict] = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        tool_msgs = [m for m in kwargs["messages"] if m.get("role") == "tool"]
        step = len(tool_msgs)
        if step == 0:
            return _Response(None, [_ToolCall("c1", "file_read", {"path": "input/sales.csv"})])
        if step == 1:
            rows = [
                r
                for r in csv.DictReader(tool_msgs[0]["content"].splitlines())
                if r["status"] == "paid"
            ]
            lines = ["order_id,region,amount,status"] + [
                ",".join([r["order_id"], r["region"], r["amount"], r["status"]]) for r in rows
            ]
            body = "\n".join(lines) + "\n"
            return _Response(
                None,
                [
                    _ToolCall(
                        "c2", "file_write", {"path": "artifacts/paid_rows.csv", "content": body}
                    )
                ],
            )
        if step == 2:
            return _Response(
                None, [_ToolCall("c3", "file_read", {"path": "artifacts/paid_rows.csv"})]
            )
        if step == 3:
            kept = list(csv.DictReader(tool_msgs[-1]["content"].splitlines()))
            by_region: dict[str, dict[str, float | int]] = {}
            for r in kept:
                bucket = by_region.setdefault(r["region"], {"amount": 0.0, "orders": 0})
                bucket["amount"] = round(float(bucket["amount"]) + float(r["amount"]), 2)
                bucket["orders"] = int(bucket["orders"]) + 1
            summary = {
                "total_amount": round(sum(float(r["amount"]) for r in kept), 2),
                "total_orders": len(kept),
                "by_region": {k: by_region[k] for k in sorted(by_region)},
            }
            return _Response(
                None,
                [
                    _ToolCall(
                        "c4",
                        "file_write",
                        {
                            "path": "artifacts/summary.json",
                            "content": json.dumps(summary, indent=2) + "\n",
                        },
                    )
                ],
            )
        return _Response("汇总报告已生成")


class _Chat:
    def __init__(self, completions: ScriptedCompletions) -> None:
        self.completions = completions


class OfflineClient:
    def __init__(self) -> None:
        self.completions = ScriptedCompletions()
        self.chat = _Chat(self.completions)


def gateway(module: str, client: OfflineClient) -> LLMGateway:
    return LLMGateway(
        model=MODEL,
        client=client,
        module=module,
        max_retries=0,
        base_delay=0.0,
    )


def prepare_input(sandbox_root: Path, seed: Path) -> None:
    target = sandbox_root / "input"
    target.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(seed, target / "sales.csv")


def run_contractnet(out: Path, seed: Path) -> tuple[Path, LLMGateway]:
    root = out / "contractnet_sandbox"
    root.mkdir(parents=True, exist_ok=True)
    client = OfflineClient()
    llm = gateway("agent", client)
    sandbox = ToolSandbox(workspace=str(root))

    contract = Contract(
        task_id="task_main",
        task_type="code",
        description=GOAL,
        output_spec=OutputSpec(kind="text"),
        constraints=ContractConstraints(max_tokens=BUDGET),
    )
    agent = BaseAgent("a1", "Coder", ["code"], llm=llm, sandbox=sandbox, tools=TOOLS)
    orch = Orchestrator(
        planner=Mock(),
        auctioneer=Auctioneer(ScoringWeights()),
        quality_gate=QualityGate(),
    )
    orch.planner.plan.return_value = TaskDAG(
        tasks={"task_main": Task(task_id="task_main", description=GOAL, task_type="code")}
    )
    orch.register(agent)

    prepare_input(root / "task_main", seed)
    result = orch.run(GOAL)
    print(
        f"ContractNet: success={result.success} artifacts={len(result.artifacts)} llm_calls={len(client.completions.calls)}"
    )
    return root / "task_main" / "artifacts", llm


def run_single_agent(out: Path, seed: Path) -> tuple[Path, LLMGateway]:
    root = out / "single_agent_sandbox"
    root.mkdir(parents=True, exist_ok=True)
    client = OfflineClient()
    llm = gateway("agent", client)
    sandbox = ToolSandbox(workspace=str(root))
    prepare_input(root, seed)

    agent = BaseAgent("a1", "Coder", ["code"], llm=llm, sandbox=sandbox, tools=TOOLS)
    contract = Contract(
        task_id="task_main",
        task_type="code",
        description=GOAL,
        output_spec=OutputSpec(kind="text"),
        constraints=ContractConstraints(max_tokens=BUDGET),
    )
    art = agent.execute(contract)
    print(f"单 Agent: artifact={art.artifact_id} llm_calls={len(client.completions.calls)}")
    return root / "artifacts", llm


def grade(task: str, out: Path, artifacts: Path) -> int:
    target = out / "artifacts"
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(artifacts, target)
    result = subprocess.run(
        [sys.executable, "-X", "utf8", str(HANDOFF / task / "verify.py"), "--dir", str(out)],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    print(result.stdout.rstrip())
    return result.returncode


def main() -> int:
    parser = argparse.ArgumentParser(description="ContractNet 与单 Agent 同题对照")
    parser.add_argument("--task", default="task1_raw_to_report")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()

    seed = HANDOFF / args.task / "input" / "sales.csv"
    args.out.mkdir(parents=True, exist_ok=True)

    cn_dir = args.out / "contractnet"
    cn_dir.mkdir(exist_ok=True)
    cn_artifacts, cn_llm = run_contractnet(cn_dir, seed)
    cn_code = grade(args.task, cn_dir, cn_artifacts)

    sa_dir = args.out / "single_agent"
    sa_dir.mkdir(exist_ok=True)
    sa_artifacts, sa_llm = run_single_agent(sa_dir, seed)
    sa_code = grade(args.task, sa_dir, sa_artifacts)

    print("用量(离线 Mock)：")
    print(f"  ContractNet  {cn_llm.usage_by_module}")
    print(f"  单 Agent     {sa_llm.usage_by_module}")
    print(
        f"结果：ContractNet={'PASS' if cn_code == 0 else 'FAIL'} 单 Agent={'PASS' if sa_code == 0 else 'FAIL'}"
    )
    return 0 if cn_code == 0 and sa_code == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
