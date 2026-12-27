# W6 周末验收证据（R8 收集）

> 收集人：朱亚全 R8 ｜ 日期：2026-12-26
> 代码基线：`dev@5e774e3`（#114 已合）
> 环境：Windows · Python 3.13.9 · pytest 9.2.0
> 方法：**离线单测**（Mock / 假网关），本次未调用真实模型；真实调用证据不在此表。
> 范围：组长指定的三条 —— 重规划改接（6.1/6.2）、下游沙箱导入（6.3）、失败反馈与回放（6.4）。
> **补录**：2026-12-27，基线 `dev@178efb7`（#115/#116/#117 已合），6.5–6.7 见 §5。

## 一行结论

三条核心场景的专项用例全部通过：`test_replan.py` 18、`test_artifact_handoff.py` 12、`test_retry_feedback.py` 11。
全量 519 passed / 3 failed / 2 skipped，3 条失败均为本机环境问题（见 §4），同一提交 GitHub Actions `test` 为 success。

---

## 1. 重规划改接（6.1 / 6.2）

- **运行命令**
  ```powershell
  python -X utf8 -m pytest -q tests/test_replan.py tests/test_planner.py
  ```
- **预期**（取自 `tests/test_replan.py` 的断言与 `W6-interfaces.md` §6）
  - `test_retry_then_replace_and_run_downstream`：A 门控失败、重试耗尽触发 replan，替代图 B1→B2；`C.depends_on == ['B2']`、`A.status == REPLANNED`；B1/B2/C/D 全部 DONE 后 `success == True`，`metrics['replanned'] == 1`。
  - `test_all_leaves_replace_each_old_dependency_without_losing_other_parents`：C 原有的其他依赖（P）保留。
  - `test_parallel_replans_keep_both_edges_on_shared_child`：两条并行替代各自改接，C 同时依赖 `A_new`、`B_new`。
  - `test_invalid_plan_is_rejected_atomically`（9 组）：空图、环、重复 ID、错叶子、已结束节点等非法替代图被原子拒绝——原图不变、`success=False`、无悬空边。
  - `test_planner.py` 的 `test_replan_*`：叶子集合、输入产物继承、不改原任务、超限兜底。
- **实际结果**
  ```
  tests/test_replan.py   18 passed
  tests/test_planner.py  61 passed
  ```
- **判定**：通过。

---

## 2. 下游沙箱导入（6.3）

- **运行命令**
  ```powershell
  python -X utf8 -m pytest -q tests/test_artifact_handoff.py tests/test_task_sandbox.py
  ```
- **预期**
  - `test_downstream_imports_accepted_code_from_its_own_sandbox`：Coder 产出 `def handoff_probe(n): return n * 37 + 5`；Tester 在自己任务目录执行 `from inputs.<artifact_id> import handoff_probe` 并断言 `handoff_probe(11) == 412`，结果 `content == 'handoff OK'`。
  - `manifest.json` 的 `artifact_id` / `task_id` / `artifact_type` / `path` 与 Store 一致；任务目录里的副本内容等于上游正文；改副本不影响 Store；`source/inputs` 不存在（目录不串）。
  - `test_invalid_input_does_not_reach_agent`（5 组）：缺失 / 已退役 / 来源不对 / 路径越界 / manifest 不当输入时，Agent 不会被调用。
- **实际结果**
  ```
  tests/test_artifact_handoff.py  12 passed
  tests/test_task_sandbox.py       8 passed
  ```
- **判定**：通过。

---

## 3. 失败反馈与回放（6.4）

- **运行命令**
  ```powershell
  python -X utf8 -m pytest -q tests/test_retry_feedback.py tests/test_gateway.py
  ```
- **预期**
  - `test_contract_retry_fields_defaults_and_round_trip`：`retry_attempt` 默认 1、`retry_feedback` 默认 `None`，JSON 往返一致，`retry_attempt=0` 被 Pydantic 拒绝。
  - `test_feedback_and_attempt_drive_new_gateway_requests_and_replay`：同一任务 4 次尝试 `retry_attempt == [1, 2, 3, 4]`，`retry_feedback` 依次 `None`、第一次拒绝、第一次拒绝、最后一次拒绝；4 条请求内容互不相同、模型 `create` 调用 4 次；录制文件 4 行；用 replay 重跑时全部 `cached` 且 `create.call_count == 0`。
  - `test_real_agent_retries_semantic_rejection_and_replays`（4 组）：真实 Agent + Gateway + 门控 + 调度器，语义拒绝后重试，提示词只带最新一条反馈，重放不调模型。
  - `test_parallel_retry_prompts_only_contain_their_own_feedback`、`test_parallel_tasks_and_next_run_keep_feedback_separate`：并发任务只带各自反馈；下一轮重置为 `retry_attempt=1`。
  - `test_all_busy_between_retries_keeps_attempt_and_feedback`：重试间 `ALL_BUSY` 等待不丢 `retry_attempt` / `retry_feedback`。
  - `test_exhausted_attempts_replan_with_latest_failure_or_terminate`：尝试耗尽后带最后一次失败原因进入 replan，或明确失败。
- **实际结果**
  ```
  tests/test_retry_feedback.py  11 passed
  tests/test_gateway.py         36 passed
  ```
- **判定**：通过。

---

## 4. 全量回归与 quickstart

- **运行命令**
  ```powershell
  python -X utf8 -m pytest -q
  python -X utf8 examples/quickstart.py
  ```
- **预期**：全量无 failed；quickstart `成功：True`、`成果物：4 个`。
- **实际结果**
  - 全量：`519 passed, 3 failed, 2 skipped`
  - quickstart：`成功：True`，`成果物：4 个`，`指标：{'total_tasks': 4, 'done': 4, 'replanned': 0, 'failed': 0, 'pending': 0, 'stalled': False}`
  - CI：dev@`5e774e3` 的 `test` 结论 success（[run 51928456110](https://github.com/GuMing1234/ContractNet/actions/runs/51928456110)）

**3 条本机 failed 均为环境问题，不是本轮验收内容**：

| 失败用例 | 本机原因 | 说明 |
|---|---|---|
| `tests/test_cli.py::test_non_numeric_weight_reports_variable_name` | `click 8.1.8` 的 `CliRunner` 默认 `mix_stderr=True`，读 `result.stderr` 抛 `ValueError: stderr not separately captured` | 环境依赖版本差异；CI 的 Linux 环境通过 |
| `tests/test_cli.py::test_real_mode_reports_human_error_instead_of_traceback` | 同上 | 同上 |
| `tests/test_sandbox.py::test_code_run_uses_task_workspace` | 本机路径 `C:\Users\朱亚全\ContractNet\...` 含中文，`code_run` 子进程按 GBK 输出 cwd，测试按 UTF-8 解码成乱码，路径比对失败 | Windows + 中文路径的环境限制；CI 的 ASCII 路径通过 |

> 说明：3 条失败与 6.1–6.4 的改动无关；三条验收专项用例全部通过。

---

## 5. 补录：6.5–6.7（2026-12-27，基线 `dev@178efb7`）

> #115 合入 Orchestrator 冲突消解（6.5–6.6），#116 合入归档前 L3 复核（6.7），#117 合入 `detect_impact` 关联校验与语义取舍证据。
> 以下为补录的端到端结果。

### 5.1 文件冲突 / 依赖违规 / 死锁退出（6.5 / 6.6）

- **运行命令**
  ```powershell
  python -X utf8 -m pytest -q tests/test_orchestrator_conflicts.py tests/test_conflict.py
  ```
- **预期**
  - `test_file_collision_is_serialized_before_dispatching_downstream`：A/B 写同一路径 → Orchestrator 应用 `serialize`：B 的旧产物退役、重跑为新任务，C 改依赖新任务，`result.success == True`，最后 `detect()` 为空。
  - `test_interface_mismatch_reruns_only_caller_and_passes_conflict_evidence`：接口冲突只重跑调用方，冲突证据进入下一份契约。
  - `test_serialization_refuses_to_rewire_a_downstream_that_has_started`：下游已开始时拒绝改接，原图不变。
  - `test_dependency_rollback_discards_only_own_output_and_waits_for_parent`：依赖违规滚回等待，只退役自己的产物。
  - `test_wait_cycle_terminates_run_according_to_existing_transitions`（2 组）：等待环 → 选定终止任务 → `success == False`、`stalled == False`。
  - `test_all_busy_waits_and_then_awards_without_a_dependency_cycle`：ALL_BUSY 等待后恢复派发。
  - `tests/test_conflict.py`：五类冲突检测与消解策略（含 `detect_impact` 关联校验、语义取舍）。
- **实际结果**
  ```
  tests/test_orchestrator_conflicts.py   7 passed
  tests/test_conflict.py                27 passed
  ```
- **判定**：通过。

### 5.2 归档前 L3 影响复核（6.7）

- **运行命令**
  ```powershell
  python -X utf8 -m pytest -q tests/test_l3_archive_recheck.py tests/test_quality_gate.py
  ```
- **预期**
  - `test_cli_shares_store_with_quality_gate`：CLI 构造的 Orchestrator 与 QualityGate 共用同一个 Store。
  - `test_concurrent_impact_candidates_are_rechecked_before_store_write`（3 组）：并发两个候选写同一路径 → 后到被拒并重试；`max_retries=1` 时整轮失败且只写 1 次；重试后成功，旧候选未写入 Store；不同路径并行不重试。
  - `test_actual_file_write_retries_after_impact_and_hands_off_to_child`：真实工具写入冲突 → 重试 → 下游拿到新内容。
  - `tests/test_quality_gate.py`：L3 短路、无裁判 `score=None`、文件/接口/语义冲突证据、共享 Store 冲突→重试。
- **实际结果**
  ```
  tests/test_l3_archive_recheck.py  5 passed
  tests/test_quality_gate.py       52 passed, 1 skipped
  ```
- **判定**：通过。

### 5.3 更新后的全量结果

- `python -X utf8 -m pytest -q`：**534 passed, 3 failed, 2 skipped**（3 条 failed 同 §4 的本机环境原因）。
- `python -X utf8 examples/quickstart.py`：`成功：True`，`成果物：4 个`。
- 相比 12-26 收集时的 519 passed，新增 15 条通过用例（#115/#116/#117）。

### 5.4 仍待确认

- 强制终止 `PENDING/BIDDING → FAILED` 的状态表变更（#115 现按现有状态表让整轮失败退出并记录受害任务）需团队确认。
- 冲突 / 死锁 / L3 的补录以本节为准，待组长汇总。

---

## 附：复现方式

```powershell
git fetch upstream
git checkout 178efb7
python -X utf8 -m pytest -q tests/test_replan.py tests/test_planner.py
python -X utf8 -m pytest -q tests/test_artifact_handoff.py tests/test_task_sandbox.py
python -X utf8 -m pytest -q tests/test_retry_feedback.py tests/test_gateway.py
python -X utf8 -m pytest -q tests/test_orchestrator_conflicts.py tests/test_conflict.py
python -X utf8 -m pytest -q tests/test_l3_archive_recheck.py tests/test_quality_gate.py
python -X utf8 -m pytest -q
python -X utf8 examples/quickstart.py
```
