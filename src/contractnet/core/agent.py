'''Agent —— 执行单元。

职责：竞标、执行契约、上报结果
不负责：决定谁中标、校验质量、直接和其他 Agent 通信

⚠️ 本项目的核心纪律：Agent 之间禁止直接通信，所有协作走契约。
'''

from __future__ import annotations

import ast
import json
import logging
import re
from abc import ABC
from typing import TYPE_CHECKING

from contractnet.core.types import Artifact, Bid, Contract, LLMResponse, ToolCall
from contractnet.tools.schema import tool_schemas

if TYPE_CHECKING:
    from contractnet.llm.gateway import LLMGateway
    from contractnet.memory.agent_memory import AgentMemory
    from contractnet.tools.sandbox import ToolSandbox

logger = logging.getLogger(__name__)

_CODE_NODES = (
    ast.Import,
    ast.ImportFrom,
    ast.FunctionDef,
    ast.AsyncFunctionDef,
    ast.ClassDef,
    ast.Assign,
    ast.AnnAssign,
    ast.AugAssign,
    ast.For,
    ast.AsyncFor,
    ast.While,
    ast.If,
    ast.With,
    ast.AsyncWith,
    ast.Try,
    ast.Return,
    ast.Raise,
    ast.Assert,
    ast.Call,
)


def _unwrap_code_fence(text: str) -> str | None:
    '''仅当整段内容被一对代码围栏完整包裹时，返回围栏内的正文。'''
    lines = text.strip().splitlines()
    if len(lines) < 3:
        return None
    if not lines[0].startswith('```') or lines[-1].strip() != '```':
        return None
    return '\n'.join(lines[1:-1])


def _infer_artifact_type(content: str) -> str:
    '''按产出内容推断 artifact_type：数据 > 代码 > 报告 > 普通文本。'''
    text = (content or '').strip()
    if not text:
        return 'text'
    candidate = _unwrap_code_fence(text) or text
    for sample in (text, candidate):
        try:
            parsed = json.loads(sample)
        except (json.JSONDecodeError, TypeError, ValueError):
            continue
        if isinstance(parsed, (dict, list)):
            return 'data'
    try:
        tree = ast.parse(candidate)
    except (SyntaxError, ValueError):
        tree = None
    if tree is not None and any(isinstance(node, _CODE_NODES) for node in ast.walk(tree)):
        return 'code'
    if re.match(r'^#{1,6}\s', candidate):
        return 'report'
    return 'text'


def _prepare_artifact_content(content: str) -> tuple[str, str]:
    '''推断 artifact_type；只有完整围栏包裹的代码或数据才提取正文。'''
    artifact_type = _infer_artifact_type(content)
    if artifact_type in ('code', 'data'):
        unwrapped = _unwrap_code_fence(content)
        if unwrapped is not None:
            content = unwrapped
    return content, artifact_type


class BaseAgent(ABC):  # noqa: B024 - W3 先用具体类，W4 再决定是否拆子类
    '''所有 Agent 的基类。

    子类必须实现 execute()。
    '''

    def __init__(
        self,
        agent_id: str,
        name: str,
        task_types: list[str],
        llm: LLMGateway | None = None,
        sandbox: ToolSandbox | None = None,
        tools: list[str] | None = None,
        memory: AgentMemory | None = None,
    ) -> None:
        self._agent_id = agent_id
        self.name = name
        self.task_types = task_types  # '*' 表示通配（兜底 Agent）
        self.tools = list(tools or [])
        tool_schemas(self.tools)  # 构造期校验工具名，未知名字立即抛 ValueError
        self.llm = llm
        self.sandbox = sandbox
        self.memory = memory
        self._busy = False

    @property
    def agent_id(self) -> str:
        return self._agent_id

    @property
    def is_busy(self) -> bool:
        return self._busy

    def set_busy(self, busy: bool) -> None:
        '''由 Orchestrator 在 submit 之前置 True、任务结束后置 False（ADR-10 / ADR-16）。
        is_busy 保持只读，唯一写方是 Orchestrator。'''
        self._busy = busy

    def bid(self, contract: Contract) -> Bid | None:
        '''评估是否竞标。返回 None 表示不参与。

        TODO(W3): 换成能力匹配 + 历史成功率。
                 ⚠️ 一定要用 contract.task_type 判断，不要去描述文字里找关键词。
                 ⚠️ 通配 Agent 的 capability 要略低于精确匹配，否则它总赢。
        '''
        if '*' not in self.task_types and contract.task_type not in self.task_types:
            return None
        return Bid(
            contract_id=contract.contract_id,
            agent_id=self.agent_id,
            capability=0.5,
            estimated_cost=1000,
            confidence=0.5,
        )

    def execute(self, contract: Contract) -> Artifact:
        '''执行契约，产出成果物。
        '''
        #保留假实行，保证quickstart不退化
        if self.llm is None:
            content = f'[{self.name}] 干完了：{contract.description}'
            content, artifact_type = _prepare_artifact_content(content)
            return Artifact(
                task_id=contract.task_id,
                content=content,
                artifact_type=artifact_type,
            )

        allowed_tools = self._allowed_tool_names(contract)
        schemas = tool_schemas(allowed_tools)
        messages=self._build_messages(contract)
        steps=0
        last_content = ''

        while steps<contract.deadline_steps:
            resp=self.llm.chat(messages,tools=schemas or None)
            last_content=resp.content

            if not resp.tool_calls:
                break

            messages.append(self._assistant_message(resp))

            for call in resp.tool_calls:
                content = self._run_tool(call, set(allowed_tools))
                messages.append(
                    {
                        'role': 'tool',
                        'tool_call_id': call.id,
                        'content': content,
                    }
                )
            steps +=1

        content, artifact_type = _prepare_artifact_content(last_content)
        return Artifact(
            task_id=contract.task_id,
            content=content,
            artifact_type=artifact_type,
            quality=None,
        )


    #构造message
    def _build_messages(self, contract: Contract) -> list[dict]:
        allowed_tools = self._allowed_tool_names(contract)
        system = (
            f'你是 {self.name}（agent_id={self.agent_id}）。\n'
            f'可接任务类型：{", ".join(self.task_types)}。\n'
            f'可用工具：{", ".join(allowed_tools) or "无"}。\n'
            '工具调用不超过 3 次。\n'
            '只输出最终结果，不要编造工具结果。'
        )
        if self.memory is not None:
            try:
                reference = self.memory.reference(contract.task_type)
            except Exception as exc:  # noqa: BLE001 - memory 失败不应中断执行
                logger.warning('读取 AgentMemory 失败：%s', exc)
            else:
                if reference:
                    system += f'\n历史经验：\n{reference}'

        user = (
            f'任务类型：{contract.task_type}\n'
            f'任务描述：{contract.description}\n'
            f'期望输出：{contract.output_spec.kind}\n'
            f'约束：max_tokens={contract.constraints.max_tokens}, '
            f'required_tools={contract.constraints.required_tools}, '
            f'forbidden_tools={contract.constraints.forbidden_tools}\n'
        )
        if contract.input_artifacts:
            user += f'输入成果物 ID：{contract.input_artifacts}\n'

        return [
            {'role': 'system', 'content': system},
            {'role': 'user', 'content': user},
        ]

    def _allowed_tool_names(self, contract: Contract) -> list[str]:
        '''返回本契约允许使用的工具名（self.tools 减去 forbidden_tools）。'''
        forbidden = set(contract.constraints.forbidden_tools)
        return [name for name in self.tools if name not in forbidden]

    @staticmethod
    def _assistant_message(resp: LLMResponse) -> dict:
        '''优先原样回填 raw_message；没有时按 OpenAI 格式重建。'''
        if resp.raw_message is not None:
            message = dict(resp.raw_message)
            message.setdefault('role', 'assistant')
            return message

        message: dict = {'role': 'assistant', 'content': resp.content}
        if resp.tool_calls:
            message['tool_calls'] = [
                {
                    'id': call.id,
                    'type': 'function',
                    'function': {
                        'name': call.name,
                        'arguments': json.dumps(call.args, ensure_ascii=False),
                    },
                }
                for call in resp.tool_calls
            ]
        return message

    def _run_tool(self, call: ToolCall, allowed_tools: set[str]) -> str:
        '''执行一次工具；任何失败都转成字符串，不抛给 ReAct 循环。'''
        if call.name not in allowed_tools:
            return f'Error: 工具 {call.name} 不在允许列表中'

        if call.args_error:
            return f'Error: {call.args_error}'

        if self.sandbox is None:
            return 'Error: 沙箱未注入'

        try:
            result = self.sandbox.execute(call.name, call.args)
        except Exception as exc:  # noqa: BLE001 - 工具异常要给模型看
            logger.warning('工具 %s 执行异常：%s', call.name, exc)
            return f'Error: {exc}'

        return result.content
