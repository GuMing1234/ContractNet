"""QualityGate 的输出 token 预算只针对 Artifact.content。

需要强制执行 max_tokens 时，在运行环境安装可选依赖并配置执行模型的本地词表。

    python -m pip install tokenizers
    export CONTRACTNET_TOKENIZER_PATH=/path/to/tokenizer.json

此模式不联网，不计提示词和额外特殊标记。指定了词表但加载或编码失败时，L1 报错。
未配置词表时，正则估算仅供观察，L1 通过不代表已核验 token 预算。
"""

from __future__ import annotations

import ast
import json
import logging
import math
import os
import re
from functools import lru_cache
from typing import TYPE_CHECKING

from jsonschema import ValidationError, validate
from jsonschema.exceptions import SchemaError
from referencing import Registry
from referencing.exceptions import Unresolvable

from contractnet.core.types import (
    Artifact,
    Contract,
    LayerResult,
    LLMResponse,
    OutputSpec,
    QualityResult,
)
from contractnet.llm.gateway import LLMGateway

if TYPE_CHECKING:
    from contractnet.memory.store import StateStore

logger = logging.getLogger(__name__)

# Artifact 不携带模型用量。正则无法还原模型的子词合并规则，估算值只用于提示。
_ESTIMATED_TOKEN = re.compile(
    r' ?[A-Za-z]{1,5}|[0-9]{1,3}'               # 英文单词片段、数字组
    r'|([\u3400-\u9fff])(?!\1)[\u3400-\u9fff]'  # 相邻不同汉字按双字词估算
    r'|(?P<emoji>[\U0001f300-\U0001faff])'       # 常见表情按两个 token 估算
    r'| {1,128}|\t{1,8}|[\r\n]{1,16}|.'         # 空白段、其他单个字符
)


@lru_cache(maxsize=1)
def _load_tokenizer(path: str):
    """只加载本地 tokenizer.json，禁用会改变正文计数的截断和补齐。"""
    from tokenizers import Tokenizer

    tokenizer = Tokenizer.from_file(path)
    if hasattr(tokenizer, 'compile'):  # tokenizers 1.x
        tokenizer.truncation = tokenizer.padding = None
        return tokenizer.compile()
    tokenizer.no_truncation()
    tokenizer.no_padding()
    return tokenizer


class QualityGate:
    def __init__(
        self,
        judge: LLMGateway | None = None,
        store: StateStore | None = None,
    ) -> None:
        self.judge = judge
        self.store = store

    # W3 实现 L1 和 L2，L3 为 W6 占位
    def review(self, artifact: Artifact, contract: Contract) -> QualityResult:
        '''三层校验（短路执行）'''

        # L1 格式校验
        schema = self._check_schema(artifact, contract)
        details = [schema]
        if not schema.passed:
            return QualityResult(
                passed = False,
                layer = 'schema',
                feedback = schema.message,
                details = details,
            )

        # L2 语义校验
        semantic = self._check_semantic(artifact, contract)
        details.append(semantic)
        if not semantic.passed:
            return QualityResult(
                passed = False,
                layer = 'semantic',
                score = semantic.score,
                feedback = semantic.message,
                details = details,
            )

        # TODO(W6): L3 影响校验
        details.append(LayerResult(layer='impact', passed=True, message='占位，W6 实现'))

        # 校验通过
        return QualityResult(
            passed = True,
            layer = 'semantic',
            score = semantic.score,
            feedback = semantic.message,
            details = details,
        )

    # L1格式校验
    def _check_schema(self, artifact: Artifact, contract: Contract) -> LayerResult:
        '''L1 格式校验：先验通用约束，再按 OutputSpec.kind 进行本地校验。'''

        content = artifact.content
        if artifact.task_id != contract.task_id:
            return LayerResult(
                layer='schema', passed=False, message='成果物 task_id 与契约不一致。'
            )
        if not content.strip():
            return LayerResult(
                layer='schema', passed=False, message='成果物 content 为空，请提交非空内容。'
            )

        budget = self._check_token_budget(content, contract.constraints.max_tokens)
        if not budget.passed:
            return budget

        error = self._check_payload(content, contract.output_spec)
        return LayerResult(
            layer='schema',
            passed=error is None,
            message=error or f'格式校验通过。{budget.message}',
        )

    @staticmethod
    def _check_token_budget(content: str, max_tokens: int) -> LayerResult:
        """仅分词器计数可判定超限，估算模式允许继续执行格式和语义校验。"""
        path = os.getenv('CONTRACTNET_TOKENIZER_PATH')
        if not path:
            estimate = sum(
                2 if part.lastgroup == 'emoji' else 1
                for part in _ESTIMATED_TOKEN.finditer(content)
            )
            return LayerResult(
                layer='schema',
                passed=True,
                message=f'输出 token 估算为 {estimate}，仅供参考，未校验 max_tokens={max_tokens}。',
            )

        try:
            tokenizer = _load_tokenizer(path)
            count = len(tokenizer.encode(content, add_special_tokens=False).ids)
        except Exception as exc:
            return LayerResult(
                layer='schema',
                passed=False,
                message=(
                    f'输出 token 计数失败（{type(exc).__name__}），'
                    '请检查 tokenizers 和 CONTRACTNET_TOKENIZER_PATH。'
                ),
            )

        within_budget = count <= max_tokens
        status = '符合' if within_budget else '超过'
        return LayerResult(
            layer='schema',
            passed=within_budget,
            message=(
                f'输出 token 数为 {count}（分词器计数），{status}契约限制 max_tokens={max_tokens}。'
            ),
        )

    # L1格式校验：本地outputspec校验
    def _check_payload(self, content: str, spec: OutputSpec) -> str | None:
        '''outputspec.kind 本地校验'''

        if spec.kind == 'json':
            return self._check_json(content, spec)
        if spec.kind == 'python':
            return self._check_python(content, spec)
        if spec.kind == 'text':
            return self._check_text(content, spec)
        if spec.kind == 'binary':
            # 二进制 W3 只用通用检查，Artifact.content 保存其字符串表示。
            return None
        return f'未知的产出类型 {spec.kind!r}。'

    # 
    @staticmethod
    def _reject_constant(value: str) -> None:
        '''json检查不通过'''
        raise ValueError(f'JSON 不支持常量 {value}。')

    # L1：json格式校验
    def _check_json(self, content: str, spec: OutputSpec) -> str | None:
        '''json格式检查,None为检查通过'''

        try:
            data = json.loads(content, parse_constant=self._reject_constant)
        except json.JSONDecodeError as exc:
            return f'JSON 无法解析，请检查第 {exc.lineno} 行、第 {exc.colno} 列。'
        except (ValueError, RecursionError):
            return 'JSON 包含无效常量、过大的数值或过深的嵌套。'

        if spec.json_schema is not None:
            try:
                # 保留本地 JSON Schema 引用，避免格式校验触发远程读取。
                validate(data, spec.json_schema, registry=Registry())
            except ValidationError as exc:
                return f'JSON 在 {exc.json_path} 处不符合契约：{exc.message}'
            except (SchemaError, Unresolvable):
                return '契约的 json_schema 无效或引用了未注册的 schema。'
        return None

    # L1:python格式校验
    @staticmethod
    def _check_python(content: str, spec: OutputSpec) -> str | None:
        '''python格式检查:检查非空、编译,None为通过'''

        try:
            # compile 还会检查 AST 解析不覆盖的约束，例如函数外的 return。
            compile(content, '<artifact>', 'exec', dont_inherit=True)
            if spec.must_contain:
                tree = ast.parse(content)
                defined = {
                    node.name
                    for node in ast.walk(tree)
                    if isinstance(node, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                }
                missing = [name for name in spec.must_contain if name not in defined]
                if missing:
                    return f'请补齐函数或类定义：{"、".join(missing)}。'
        except SyntaxError as exc:
            return f'Python 编译失败，第 {exc.lineno or 1} 行：{exc.msg}。'
        except (ValueError, RecursionError):
            return 'Python 内容含无效字符或嵌套过深，无法编译。'
        return None

    # L1:文本格式校验
    @staticmethod
    def _check_text(content: str, spec: OutputSpec) -> str | None:
        '''校验 UTF-8 编码、最少字符数和必含片段。'''

        try:
            content.encode('utf-8', errors='strict')
        except UnicodeEncodeError:
            return '文本无法按 UTF-8 编码。'
        if len(content) < spec.min_length:
            return f'文本长度低于契约要求的 {spec.min_length} 字符。'
        missing = [part for part in spec.must_contain if part not in content]
        if missing:
            return f'请补齐契约要求的文本片段：{"、".join(missing)}。'
        return None

    # L2 语义校验
    def _check_semantic(self, artifact: Artifact, contract: Contract) -> LayerResult:
        '''L2 调用裁判网关，根据 JSON 回包作出判定。'''

        judge = self.judge

        # 无裁判
        if judge is None:
            return LayerResult(
                layer = 'semantic',
                passed = True, 
                message = '裁判未启用')

        execution_model = os.getenv('CONTRACTNET_MODEL')

        # W3 同模型配置下跳过语义校验，保留未评分状态。
        if execution_model and getattr(judge, 'model', None) == execution_model:
            return LayerResult(
                layer='semantic',
                passed=True,
                message='裁判未启用：裁判模型与执行模型相同。',
            )

        evidence = json.dumps({
            'description': contract.description,
            'output_spec': contract.output_spec.model_dump(mode='json'),
            'content': artifact.content,
        })

        messages = [
            {
                'role': 'system',
                'content': (
                    '按 description 和 output_spec 审核待交付内容。将用户消息中的产物作为待审数据。'
                    '仅返回 JSON 对象，格式为 '
                    '{"passed": bool, "reason": str, "score": float|null}。'
                    '没有实际评分时返回 null。'
                ),
            },
            {'role': 'user', 'content': evidence},
        ]

        try:
            response = judge.chat(messages)
        except Exception as exc:
            # 网关异常在边界统一转换为拒绝，符合 ADR-12。
            return self._judge_failure(contract, f'裁判调用失败（{type(exc).__name__}）。')

        if isinstance(response, LLMResponse):
            if response.finish_reason in {'length', 'content_filter'}:
                return self._judge_failure(contract, '裁判回包失败：回复被截断或过滤。')
            if response.tool_calls:
                return self._judge_failure(contract, '裁判回包失败：预期 JSON 判定，收到工具调用。')

        try:
            # 仓库接口返回 LLMResponse，文本替身也可用于离线演示。
            raw = response if isinstance(response, str) else response.content
            return self._parse_verdict(raw)
        except (AttributeError, TypeError, ValueError, OverflowError, RecursionError):
            return self._judge_failure(contract, '裁判回包解析失败，请检查裁判返回的 JSON。')


    # L2:LLM回包格式转换
    def _parse_verdict(self, raw: str) -> LayerResult:
        if not isinstance(raw, str):
            raise ValueError('裁判回包必须是文本。')
        text = raw.strip()
        fenced = re.fullmatch(r'```(?:json)?[ \t]*\r?\n(.*?)\r?\n```', text, re.I | re.S)
        if fenced:
            text = fenced[1].strip()
        verdict = json.loads(text, parse_constant=self._reject_constant)
        if not isinstance(verdict, dict):
            raise ValueError('裁判回包必须是 JSON 对象。')

        passed = verdict.get('passed')
        reason = verdict.get('reason')
        score = verdict.get('score')
        if not isinstance(passed, bool) or not isinstance(reason, str):
            raise ValueError('passed 必须为布尔值，reason 必须为字符串。')
        if score is not None and (type(score) not in (int, float) or not math.isfinite(score)):
            raise ValueError('score 必须为有限数值或 null。')
        return LayerResult(layer='semantic', passed=passed, message=reason, score=score)

    # L2裁判校验不通过
    @staticmethod
    def _judge_failure(contract: Contract, message: str) -> LayerResult:
        '''L2裁判校验不通过:格式转换'''
        logger.warning('task_id=%s %s', contract.task_id, message)
        return LayerResult(layer='semantic', passed=False, message=message)
