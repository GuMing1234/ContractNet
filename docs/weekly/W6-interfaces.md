# W6 跨模块接口对齐（12-21 RFC）

> 负责人 R1 宋旭涛 · 开发基线 `dev@b521e62` · 供 R2–R8 对齐。本文是 12/21 拟定的接口口径，成员确认与冻结字段的 24 小时通知尚待完成。实现时间为 12/22–23，统一联调 12/24–25。

## 1. 本周边界

| 任务 | 负责模块 | 交付给下游 |
| --- | --- | --- |
| 6.1 / 6.2 | R2 Planner、R1 Orchestrator | 合法替代 DAG、末端 ID、依赖改接、失败出口 |
| 6.3 | R1 Orchestrator、R4 Agent、R5 Sandbox、R7 Store | 已验收 Artifact ID、内容、任务目录内可读文件 |
| 6.4 | R4 Agent、R5 Gateway、R1 Orchestrator | 结构化反馈、重试序号、新请求及回放证据 |
| 6.5 / 6.6 | R7 ConflictResolver、R3 Auctioneer、R1 Orchestrator | 五类冲突、消解动作、等待/退出及重新授标 |
| 6.7 | R6 QualityGate、R7 ConflictResolver、R1 Orchestrator | L3 影响证据、短路、归档前复核 |
| 6.8 | R1 / R8 / 全员 | 5.4 对照汇总与可复现验收记录 |

## 2. 重规划与依赖改接（R2 / R1 / R3）

保留 `Planner.replan(failed_task: Task, reason: str) -> tuple[TaskDAG, list[str]]`。第二项是**替代 DAG 的全部叶子 task_id**，即没有被该 DAG 内其他节点依赖的节点。当前 `planner.py` 占位 docstring 将其写成已改接的下游 ID，实现时按此口径修正文档。

- Planner 返回非空、无环、唯一 ID、内部依赖闭合、节点均为 PENDING 的新图。失败任务 `depth >= 3` 时不再拆分；允许拆分时，新图根的 depth 为原任务 depth + 1，后续节点按最长依赖链递增。超过上限的节点不再触发下一次拆分。返回非法、空图或无法规划时抛出明确异常，交由 R1 记录并终止该失败任务。
- Orchestrator 在现有状态还可转移时调用 replan，失败反馈使用 `layer + feedback`。重试耗尽后，如果替代图有效，先校验与原图 ID 不冲突、叶子集合正确、改接后无环、待改接的下游尚未开始，再在同一临界区执行：替代根继承旧任务的 `depends_on` 和输入 ID，原任务的直接下游用所有新图叶子替换原 ID，保留其他依赖并去重，必要时更新下游 depth，旧任务置 REPLANNED。
- 对原 `P → A → C`，若替代图为 `B1 → B2`，结果是 `P → B1 → B2 → C`，A 保留为 REPLANNED 历史节点。C 的其他依赖不丢失。替代图校验失败时，原图拓扑保持完整，A 走 FAILED，C 不会越过未完成的依赖。
- 新节点走原竞标主路径；R3 保持 `AuctionResult`、`NoBidReason` 和 `_award_lock` 授标约定。ALL_BUSY 保持 PENDING、按墙钟等待，不消耗重试/放宽额度；等待超限或真正无就绪且无在途任务要有明确 `stalled` 或失败出口。
- 已成功替换的历史 REPLANNED 计为合法终态。`RunResult.success` 只有在所有实际分支成功、无未解决冲突且其余节点为 DONE/REPLANNED 时为 True；非法替代、替代失败、IMPOSSIBLE、stalled 都返回 False。

门控重试耗尽后的语义细化是首个集成用例。格式失败/执行异常/超时也须记录具体原因，若适用现有重试资源策略，按设计 §5.1 与 §4.6 落地；超时回收必须在宣布终态前决定策略，防止晚返回线程覆盖新状态。模型切换或其他资源字段如需额外扩展，由 R2/R1 提出接口并走通知流程，质量阈值保持不变。

## 3. 成果物交接（R1 / R4 / R5 / R7）

现有 `Task.input_artifacts` / `Contract.input_artifacts` 仍是 `list[str]`，每个字符串是 Store 中的 `artifact_id`。现有 `Artifact.content` 是正文，`output_artifact_id` 是任务产出索引。

1. R1 在调度线程收集 worker 返回的验收结果时，先归档合格 Artifact、填入 `output_artifact_id`，再令任务 DONE，使可调度依赖与 Store 在同一提交边界生效。当前 worker 提前标记 DONE 的顺序需调整；超时、取消、未通过门控的迟到产物无资格归档。
2. 下游派发前，R1 从全部 DONE 前置任务收集产出 ID，与原显式输入合并去重；R7 的 `get_artifact(id)` 提供已验收正文。缺失、任务未 DONE 或失效的来源记录明确错误，进入依赖等待/失败路径，不发布空输入。
3. R5 提供任务沙箱内的输入物化入口，建议 `ToolSandbox.materialize_inputs(artifacts: list[Artifact]) -> None`。R1 使用已获授权的任务沙箱调用，在 `<workspace>/<task_id>/inputs/` 下按安全的 artifact ID 和 W5 类型扩展名生成正文文件及 `manifest.json`，禁止路径越界、重复 ID 覆盖及从模型路径直接拼绝对路径。manifest 至少包含 `artifact_id`、`task_id`、`artifact_type`、相对 `path`。Store 保留正本，工作目录中的副本不会影响其他任务。
4. R4 将契约中的输入 ID、可读相对目录与 manifest 引入 prompt。Python code 产物的文件名采用合法模块名（如 `inputs/art_abc.py`），测试 Agent 能从自己的目录导入其中的函数。兼容无输入、无模型、无沙箱的旧路径；有必需输入却无法提供时明确报错。
5. R1 在归档时利用现有 `Artifact.provenance` 填入生产契约/Agent/父成果物 ID；后续可回查消费关系。R7 提供与调度一致的有效成果物快照；如需撤销违规归档，建议新增 `retire_artifact(artifact_id: str) -> bool`，使其不再出现在有效读取与下游输入中，保留原事件/证据。退役约定由 R7 确认。

**文件冲突证据。** 当前 `Artifact.file_path` 在 Agent 产出时为空。R4/R5 应提供可信的逻辑相对路径，例如成功 `file_write` 且内容与最终 Artifact 对应时记录其规范化路径。物理任务目录各自不同，冲突检测比较逻辑路径。无路径证据时记录未覆盖；不凭 task_id 或导出文件名推断两个任务写了同一逻辑文件。多文件产出的映射后续按实际证据补齐。

## 4. 失败反馈与缓存（R1 / R4 / R5）

拟扩展 `Contract` 两个有默认值的字段，`retry_attempt: int = 1`（首次 1，随后递增）和 `retry_feedback: QualityResult | None = None`。R1 按 task 保存最近一次拒绝结果，在下一份契约传入；R4 将重试序号、失败层、feedback 及 relevant details 写入下一次用户消息，禁止将失败产物误当成已验收输入。首次执行仍兼容原接口。

R5 保持 `LLMGateway.chat/complete` 签名与录制/回放规则。Gateway 的真实缓存键包含请求消息，因此重试消息含 task ID、序号与反馈后，每次尝试形成可追踪的新请求。模拟可返回相同内容，但需验证确实再次请求执行模型；实时运行的新尝试不能误命中前次响应缓存，回放仍按相同新键查找记录。失败次数有界，达到 `max_retries` 后由 R1 转重规划或明确失败。Windows 下复测 `code_run(language=python)`，bash 内调用 Python 的兼容问题由 R5 确认解释器语义。

## 5. Conflict / Resolution / L3（R7 / R6 / R1）

保留 `ConflictResolver.detect(dag: TaskDAG, store=None) -> list[Conflict]` 与 `resolve(conflict: Conflict, dag: TaskDAG) -> Resolution`；R7 返回证据和方案，R1 是 DAG、状态、归档的唯一写者。

拟新增/扩展以下 Pydantic 数据（字段名称待 24 小时确认，示例为接口草案）：

| 类型 | 数据形状 |
| --- | --- |
| `Conflict` | 原字段保留；`conflict_type: ConflictType`（同现有字符串值），`task_ids: list[str]`、`artifact_ids: list[str]` 默认空，`file_path: str \| None = None` |
| `Resolution` | `conflict_id: str`、`strategy: Literal['serialize','define_first','compare','rollback_wait','terminate']`、`dependency_edges: list[DependencyEdge]`、`retry_task_ids: list[str]`、`terminate_task_ids: list[str]`、`discard_artifact_ids: list[str]`（列表默认空）、可选 `preferred_artifact_id: str \| None` |
| `DependencyEdge` | `task_id: str`、`depends_on: str`，表示前者等待后者 |
| `QualityResult` | 原字段保留，新增 `conflicts: list[Conflict]` 默认空；L3 结构化证据直接交给消解模块 |

| 冲突 | R7 检测依据 | Resolution 与 R1 应用 |
| --- | --- | --- |
| FILE_WRITE | 两个任务明确记录同一规范化逻辑路径 | `serialize`：确定前后顺序、添加无环依赖；后者使用已验收前者成果重新执行 |
| DEPENDENCY_VIOLATION | 上游依赖非 DONE 或读取非有效 Artifact | `rollback_wait`：拒绝/退役违规产物，等待前置完成后再执行 |
| DEADLOCK | 实际 wait-for/dependency graph 有环，区分暂时 ALL_BUSY | `terminate`：挑环内 retry_count 最高者（同值按 task ID 定序），停止其工作、整轮明确失败退出 |
| INTERFACE_MISMATCH | `ast` 提取已确定关联的定义/调用签名不一致 | `define_first`：定义方先行，调用方重新执行；无明确关联的同名函数不直接判冲突 |
| SEMANTIC_CONTRADICTION | 对已确定可比的成果物作独立裁判抽样（设计 20%，记录抽样和覆盖） | `compare`：以实际、可比的门控评分选择结果；无合法评分或无法裁决时返回未解决，禁止编造分数 |

R1 先校验消解动作可应用、ID 存在、依赖不会成环，再提交状态变化。W6 拟允许 Orchestrator 在确需强制终止时做 `PENDING/BIDDING -> FAILED`（现在状态表不支持），原因必须记录；非终态按原重试/重规划合法路径处理。DONE 等既有终态保持历史，若必须重新执行已结束任务则创建新任务并改接尚未启动的下游、隔离退役产物；无法安全回滚的已运行下游导致整轮失败。不得直接赋值绕过状态表。

### L3 与冲突检测的共享边界

- R7 提供候选成果物影响检查的可复用入口，建议 `detect_impact(candidate: Artifact, committed: list[Artifact], *, judge: LLMGateway | None = None) -> list[Conflict]`。它负责文件路径、AST 接口及独立裁判抽样，返回共享的 Conflict 对象；DAG 依赖和等待环仍由 `detect` 判定。
- R6 的 `QualityGate.review(artifact, contract) -> QualityResult` 及构造签名保持，只有 L1/L2 均通过才在 Store 有效成果物快照上运行 L3；排除候选自身、同任务历史失效版本。L3 冲突返回 `passed=False, layer='impact', conflicts=[...]`，详情中的未评分字段保持 None，已有真实 L2 分数保留供诊断。未配置裁判时明确记录语义抽样未校验，仍执行确定性检测；裁判调用异常按 fail-closed。
- R1 的归档是最后一个一致性检查点。多个 worker 可在同一快照上同时通过 L3，因此提交前需要针对期间新增的已验收成果物复核，避免两份互相冲突的候选同时归档。确定性检查可在提交路径处理；新增语义检查提交 worker，等待结果后再尝试归档（有界失败出口）。不在共享状态锁或主调度循环内同步调用模型。
- R7/R6 将同一份共享证据交给 R1 消解，避免相同冲突重复裁判。QualityGate 负责发现当前候选的影响，ConflictResolver 负责全局检测和生成消解方案。

## 6. 联调验收（12-24 / 25）

| 场景 | 可复现断言 | 对接人 |
| --- | --- | --- |
| A→C 替代 B1→B2 | A REPLANNED；C 依赖 B2 且保留其他依赖；替代及 C DONE；success=True | R1/R2/R3 |
| 空图、环、重复 ID、错叶子、深度超限、替代失败 | 原图保持合法；没有悬空边；拒绝产物未归档；success=False、有界退出 | R1/R2 |
| 两个独立任务、一个实际下游 | 峰值 ≥2；输入 manifest/Store ID 一致；Tester 在自己的沙箱导入 Coder 的独特函数并断言；临时文件未串目录 | R1/R4/R5/R7 |
| 门控首次语义拒绝、第二次通过 | 第二份契约带失败层/理由/尝试序号；Gateway 执行调用数为 2；只归档通过产物；回放匹配相应记录 | R1/R4/R5 |
| 文件冲突、依赖违规、等待环 | 真实检测分别生成三类 Conflict，应用串行化、回滚等待、强制终止；ALL_BUSY 暂时等待不误判环 | R1/R3/R7 |
| 接口不一致、语义矛盾 | AST 稳定正反例；可控裁判记录实际抽样与返回；定义方先行/比较策略实际执行 | R1/R6/R7 |
| L3 短路及并发归档 | L1/L2 失败时 L3 调用数为 0；无裁判 score=None；已提交产物与后到候选实际冲突时后者不会被错误归档 | R1/R6/R7 |

各模块 PR 先运行现有对应测试（`tests/test_planner.py`、`tests/test_orchestrator.py`、`tests/test_agent.py`、`tests/test_sandbox.py`、`tests/test_gateway.py`、`tests/test_store.py`、`tests/test_quality_gate.py`、`tests/test_auctioneer.py`），新增用例随各任务 PR 提交；最终统一跑 `python -X utf8 -m pytest -q` 和 `python -X utf8 examples/quickstart.py`。变更冻结类型时同时执行 `tests/test_domain_model.py`、`tests/test_task_transitions.py` 与 `tests/test_interfaces.py`。R8 记录成功/失败路径、真实请求与离线证据、归档与冲突结果；单测通过与真实模型结果分开记。

## 7. 通知与确认项

- 24 小时通知范围：`Contract.retry_attempt/retry_feedback`、`Conflict` 结构与枚举、`QualityResult.conflicts`、新增 `Resolution/DependencyEdge`、强制终止的状态转移；R5 输入物化入口、R7 Store 退役入口和影响检测共享入口一并公示。确认后统一更新 `core/types.py`、设计 §3/§6 及接口测试。
- R2 确认叶子语义及 depth 上限；R4/R5/R7 确认输入文件命名、反馈和缓存；R3/R7 确认 wait-for graph、终止规则；R6/R7 确认 L3 共享检测及 score/失败语义。
- R6 因 W5 组会缺席，6.7 工期及认领需本人回复。R2/R6 的 5.4 补交、R3 修订继续跟踪，以合入记录为准。

6.1–6.8 的完成判定仍以 [TASKS W6](../../TASKS.md) 和 [W6 周记录](W6.md) 为准。
