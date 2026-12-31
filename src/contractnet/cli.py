'''命令行入口。

用法：
    python -m contractnet.cli run "实现一个带 JWT 认证的 Todo API"
    python -m contractnet.cli run --offline "实现一个带 JWT 认证的 Todo API"
    python -m contractnet.cli run --offline --out workspace/out "写一个 hello world"
    python -m contractnet.cli info
'''

from __future__ import annotations

import json
import logging
import os
import re
from pathlib import Path
from tempfile import TemporaryDirectory

import click
from pydantic import ValidationError

from contractnet.config import ScoringWeights
from contractnet.core.agent import BaseAgent
from contractnet.core.artifact_files import ARTIFACT_EXTENSIONS
from contractnet.core.auctioneer import Auctioneer
from contractnet.core.conflict import ConflictResolver
from contractnet.core.orchestrator import Orchestrator
from contractnet.core.planner import Planner
from contractnet.core.quality_gate import QualityGate
from contractnet.core.types import RunResult
from contractnet.llm.gateway import LLMGateway
from contractnet.memory.agent_memory import AgentMemory
from contractnet.memory.store import StateStore
from contractnet.observability import Tracer, get_tracer, reset_tracer
from contractnet.tools.sandbox import ToolSandbox

logger = logging.getLogger(__name__)

_AGENT_SPECS = [
    (
        'agent_coder', 'Coder', ['code', 'design'],
        ['file_read', 'file_write', 'code_run', 'list_dir'],
    ),
    ('agent_tester', 'Tester', ['test'], ['file_read', 'code_run', 'test_run', 'list_dir']),
    ('agent_doc', 'Doc', ['doc'], ['file_read', 'file_write', 'list_dir']),
    ('agent_analyst', 'Analyst', ['analysis'], ['file_read', 'file_write', 'code_run', 'list_dir']),
    ('agent_reviewer', 'Reviewer', ['review'], ['file_read', 'list_dir']),
    ('agent_general', 'General', ['*'], ['file_read', 'file_write', 'code_run', 'list_dir']),
]


def _weight_error_hint(exc: ValueError) -> str:
    '''把 pydantic 的校验错误压成一句人话。'''
    if isinstance(exc, ValidationError):
        first = exc.errors()[0]
        # pydantic 会在自定义消息前加 "Value error, "，这里去掉再给人看。
        return str(first.get('msg') or exc).removeprefix('Value error, ')
    return str(exc)


def _build_auctioneer(use_llm: bool) -> Auctioneer:
    '''按模式构造 Auctioneer。

    - 零成本路径（`--offline` / `info` / `quickstart`）显式用默认权重：不调模型的入口
      不该因为 `.env` 里评分权重配错而崩，否则「5 分钟跑起来」的第一步就撞墙。
    - 真实路径才读配置；配错时抛一句人话（`click.ClickException` 退出码 1），
      不把 pydantic 的原始堆栈甩给用户。
    '''
    if not use_llm:
        return Auctioneer(ScoringWeights())
    try:
        return Auctioneer()
    except ValueError as exc:      # pydantic.ValidationError 是 ValueError 的子类
        raise click.ClickException(
            f'配置错误：{_weight_error_hint(exc)}。'
            '请检查 .env 中的 CONTRACTNET_W_CAPABILITY / _W_COST / _W_CONFIDENCE'
            '（三项之和必须为 1）。'
        ) from exc


def build_orchestrator(use_llm: bool = False) -> Orchestrator:
    '''组装调度器；use_llm=True 时在配置完整的情况下接入真实 LLM。'''
    planner_llm = None
    agent_llm = None
    judge_llm = None
    sandbox = None

    if use_llm:
        planner_llm = LLMGateway(module='planner')
        if planner_llm.api_key and planner_llm.base_url and planner_llm.model:
            agent_llm = LLMGateway(module='agent')
            judge_model = os.environ.get('CONTRACTNET_JUDGE_MODEL') or ''
            if not judge_model:
                logger.warning('未配置 CONTRACTNET_JUDGE_MODEL，裁判将与执行模型相同')
            judge_llm = LLMGateway(
                module='judge',
                model=judge_model or None,
                api_key=os.environ.get('CONTRACTNET_JUDGE_API_KEY') or None,
                base_url=os.environ.get('CONTRACTNET_JUDGE_BASE_URL') or None,
            )
            sandbox = ToolSandbox()
            logger.info('本次将调用真实 LLM：model=%s', planner_llm.model)
        else:
            planner_llm = None
            logger.warning('LLM 配置不完整，回退假实现')

    store = StateStore()
    orch = Orchestrator(
        conflict_resolver=ConflictResolver(),
        planner=Planner(llm=planner_llm),
        auctioneer=_build_auctioneer(use_llm),
        quality_gate=QualityGate(judge=judge_llm, store=store),
        store=store,
    )
    for agent_id, name, task_types, tools in _AGENT_SPECS:
        orch.register(
            BaseAgent(
                agent_id,
                name,
                task_types,
                llm=agent_llm,
                sandbox=sandbox,
                tools=tools,
                memory=AgentMemory(agent_id) if agent_llm is not None else None,
            )
        )
    return orch


def _export_artifacts(out: Path, result: RunResult, *, store: StateStore, tracer: Tracer) -> Path:
    '''先在同一文件系统写齐成果物、清单和 trace，再一次性发布运行目录。'''
    trace_id = tracer.trace_id
    target = out / trace_id
    try:
        out.mkdir(parents=True, exist_ok=True)
        if target.exists():
            raise click.ClickException(f'运行目录已存在，拒绝覆盖：{target}')
        # Windows 可能把临时目录重定向到另一卷，重命名两端都使用同一实际目录。
        root = out.resolve()
        with TemporaryDirectory(dir=root) as tmp:
            stage = Path(tmp) / trace_id
            stage.mkdir()
            entries = []
            for art in result.artifacts:
                # task_id 只能是文件名的一部分，绝不按模型返回的 file_path 写入。
                if not re.fullmatch(r'[\w-]+', art.task_id):
                    raise click.ClickException(f'无法用该 task_id 命名文件：{art.task_id!r}')
                filename = art.task_id + ARTIFACT_EXTENSIONS.get(art.artifact_type, '.txt')
                with (stage / filename).open('x', encoding='utf-8', newline='') as stream:
                    stream.write(art.content)
                entries.append({
                    'task_id': art.task_id,
                    'artifact_id': art.artifact_id,
                    'artifact_type': art.artifact_type,
                    'filename': filename,
                    'quality': art.quality,
                })
            manifest = {'trace_id': trace_id, 'success': result.success, 'artifacts': entries}
            with (stage / 'manifest.json').open('x', encoding='utf-8') as stream:
                json.dump(manifest, stream, ensure_ascii=False, indent=2, allow_nan=False)
                stream.write('\n')
            store.save_events(stage / 'events.jsonl', trace_id=trace_id)
            tracer.save_spans(stage / 'spans.jsonl', trace_id=trace_id)
            stage.rename(root / trace_id)
    except (OSError, ValueError) as exc:
        raise click.ClickException(f'无法导出成果物到 {target}：{exc}') from exc
    return target


@click.group()
def main() -> None:
    '''ContractNet —— 契约驱动的多 Agent 协作调度框架。'''
    logging.basicConfig(level=logging.INFO, format='%(levelname)-7s %(message)s')


@main.command()
@click.argument('goal')
@click.option('--offline', is_flag=True, help='使用假实现，不调用 LLM')
@click.option(
    '--out', type=click.Path(file_okay=False, writable=True, path_type=Path),
    help='将成果物、manifest.json、events.jsonl 和 spans.jsonl 保存到 <trace_id> 子目录',
)
def run(goal: str, offline: bool, out: Path | None) -> None:
    '''跑一个目标。'''
    # 同一进程可多次调用 CLI，每次都从新 trace 开始，目录名与 worker 日志一致。
    reset_tracer()
    tracer = get_tracer()
    orch = build_orchestrator(use_llm=not offline)
    if offline:
        mode = '离线假实现（--offline）'
    elif orch.planner.llm is not None:
        mode = f'真实 LLM（{orch.planner.llm.model}）'
    else:
        mode = '降级假实现（配置不全）'
    click.echo(f'模式：{mode}')
    result = orch.run(goal)
    click.echo('')
    click.echo('=' * 50)
    click.echo(f'成功：{result.success}')
    click.echo(f'成果物：{len(result.artifacts)} 个')
    for key, value in result.metrics.items():
        click.echo(f'  {key}: {value}')
    click.echo('=' * 50)
    for art in result.artifacts:
        click.echo(f'  quality={art.quality}  {art.content[:60]}')
    if out is not None:
        directory = _export_artifacts(out, result, store=orch.store, tracer=tracer)
        click.echo(f'成果物目录：{directory}')


@main.command()
def info() -> None:
    '''看当前有哪些 Agent。'''
    orch = build_orchestrator()
    for agent in orch._agents:
        click.echo(f'{agent.agent_id:16} {agent.name:10} task_types={agent.task_types}')


if __name__ == '__main__':
    main()
