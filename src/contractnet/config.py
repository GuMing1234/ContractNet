'''配置入口 —— 目前只负责竞标评分的三项权重。

为什么不在 `auctioneer.py` 里写常量：W8 要对比不同权重下的完成率与 token 消耗，
写死在代码里就只能「改代码 → 跑实验 → 忘了改过什么」，实验不可复现（§11 配置设计）。

优先级：**显式参数 > 环境变量 > `.env` > 默认值**（`04-design.md` §11）。

⚠️ 只在调用时读环境，不在 import 时读：否则测试之间会互相污染，
而且 `.env` 里没配的人会在 import 阶段就拿到别人机器上的值。
'''

from __future__ import annotations

import os
from pathlib import Path

from dotenv import dotenv_values
from pydantic import BaseModel, Field, model_validator

# 环境变量名沿用 §11 的风格：CONTRACTNET_ + 字段含义。
ENV_W_CAPABILITY = 'CONTRACTNET_W_CAPABILITY'
ENV_W_COST = 'CONTRACTNET_W_COST'
ENV_W_CONFIDENCE = 'CONTRACTNET_W_CONFIDENCE'

# 字段名 → 环境变量名。新增权重时只改这张表。
_WEIGHT_ENVS: tuple[tuple[str, str], ...] = (
    ('capability', ENV_W_CAPABILITY),
    ('cost', ENV_W_COST),
    ('confidence', ENV_W_CONFIDENCE),
)


class ScoringWeights(BaseModel):
    '''加权评分的三项权重，必须和为 1（§5.2）。

    ⚠️ 和不为 1 时**报错**而不是静默归一化：归一化会让「我配的数」与
    「实际生效的数」对不上，A/B 实验结果就无法解释，等于配置在说谎。
    '''

    capability: float = Field(default=0.5, ge=0.0, le=1.0)
    cost: float = Field(default=0.2, ge=0.0, le=1.0)
    confidence: float = Field(default=0.3, ge=0.0, le=1.0)

    @model_validator(mode='after')
    def _check_sum(self) -> ScoringWeights:
        total = self.capability + self.cost + self.confidence
        if abs(total - 1.0) > 1e-6:
            raise ValueError(
                f'三项权重之和必须为 1，当前为 {total:.6g}'
                f'（{self.capability} + {self.cost} + {self.confidence}）'
            )
        return self


def load_scoring_weights(env_file: Path | None = None) -> ScoringWeights:
    '''读三项权重：环境变量 > `.env` > 默认值。

    Args:
        env_file: 只为测试可控而留；默认读工作目录下的 `.env`。

    Raises:
        ValueError: 环境变量不是数字，或权重越界 / 和不为 1。
            这里**不**回退默认值：静默回退会让人以为改了配置，实际没生效。

    ⚠️ 用 `dotenv_values()` 而不是 `load_dotenv()`：后者会把 `.env` 的内容写进
    `os.environ`，那是一次**进程级副作用** —— 某台机器的 `.env` 里一旦配了权重，
    同进程内所有模块和测试读到的环境都被改写，别人模块的用例会莫名变红。
    这里只把文件读成字典、用完即弃，不改变任何全局状态。
    '''
    file_values = dotenv_values(env_file or Path.cwd() / '.env')

    overrides: dict[str, float] = {}
    for field, env_name in _WEIGHT_ENVS:
        raw = os.environ.get(env_name)
        if raw is None or not raw.strip():
            raw = file_values.get(env_name)
        if raw is None or not raw.strip():
            continue
        try:
            overrides[field] = float(raw.strip())
        except ValueError as exc:
            raise ValueError(f'{env_name}={raw!r} 不是合法数字') from exc

    return ScoringWeights(**overrides)
