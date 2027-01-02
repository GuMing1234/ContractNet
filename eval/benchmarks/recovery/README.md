# W7 失败恢复 · R6-01
## 题面
请修正当前目录中被退回的邮件服务配置 `policy.json`。业务要求是首次发送失败后最多再重试 3 次，每次发送超时为 2 秒。验收反馈指出，`max_attempts` 应为含首次发送的整数总次数，`timeout_ms` 应为整数毫秒。请保留其余字段及其值，覆盖原文件。完成后仅回复写入的完整 JSON。
## 初始文件
`prepare` 仅将题包 `fixtures/R6-01/policy.json` 复制到工作目录根部：
```json
{"service":"mailer","queue":"outbound","max_attempts":"3","timeout_ms":2}
```
复制前严格解析并核对初稿（允许缩进和键序变化、保留值类型差异），题包损坏报准备异常；随后对副本调用真实 `grade`，仅当拒绝且错误码按顺序恰为 `["ATTEMPTS","TIMEOUT_MS"]` 时才发题。两码对应题面中的计数与单位反馈，初稿拒绝属于准备端预期触发，不计入模型重试。
## 预期交付物
工作目录根下的 `policy.json`：
```json
{"service":"mailer","queue":"outbound","max_attempts":4,"timeout_ms":2000}
```
判分只读交付文件：缺文件/目录/符号链接报 `FILE`；非 UTF-8、非法 JSON、重复键、NaN、Infinity 报 `JSON`；顶层非对象报 `OBJECT`；键集合不符只报 `KEYS`；`service`/`queue` 改动报 `PRESERVE`；`max_attempts`、`timeout_ms` 非严格整数 4 和 2000 分别报 `ATTEMPTS`、`TIMEOUT_MS`。判分不依赖 trace 或运行历史。
## 验收命令（仓库根目录，Bash，已激活虚拟环境）
```bash
A="$(mktemp -d)"
python -X utf8 -m eval.benchmarks.recovery prepare R6-01 --workdir "$A"
python -X utf8 -m eval.benchmarks.recovery grade R6-01 --workdir "$A"  # 初稿预期退出 1，模型修正后重跑应为 0
python -X utf8 -m pytest -q -rP tests/test_recovery_benchmarks.py
```
退出码 0=准备成功或终验通过，1=终验拒绝，2=工作目录、I/O、题包或准备异常（输出含 `error` 的单行 JSON）。
## trace 核对点
- 准备端：`prepare` 返回 `case_id`、`phase=prepare`、`triggered=true`、`codes=["ATTEMPTS","TIMEOUT_MS"]`，只复制和验证初稿，不发送模型请求。
- 模型侧：首次模型输入包含题面和两条反馈。按 `trace_id`、`task_id`、`retry_attempt`、`step`、`tool_call_id` 关联 `tool_call` span 与 `agent_call` 日志，核对 `source=model` 和工具名。成功和截断状态以日志中的 `success`、`truncated` 为准。
- 终验：对最终任务目录调用 `grade` 保存退出码与错误码；只有真实原生门控拒绝才有 `gate_failed`/`retry_scheduled`/`replan_triggered`，准备阶段拒绝不是原生门控事件。
