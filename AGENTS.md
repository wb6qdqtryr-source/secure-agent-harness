# Agent Harness 仓库协作规则

这些规则适用于整个仓库。修改前对照 [README](README.md) 的使用流程和 [ARCHITECTURE.md](ARCHITECTURE.md) 的运行时约束。变更对外行为时同步更新相关文档，配置项变化时核对 [.env.example](.env.example)。

- 使用 Python 3.11+、FastAPI、Pydantic v2、asyncio 和 pytest。实现放在 `src/agent_harness/`，测试放在 `tests/`。Web 前端沿用 `src/agent_harness/api/static/` 下的 HTML、CSS 和原生 JavaScript。不要引入 LangChain、LangGraph 或 TypeScript。
- 密钥从服务端环境变量读取。仅在 `.env.example` 提供占位配置。禁止硬编码密钥，禁止将密钥写入前端、响应、日志或测试样例。
- 每个里程碑都要提供可离线运行的 pytest 测试。使用脚本模型、`httpx.MockTransport`、进程内 ASGI 和临时目录。保留外部套接字与 DNS 禁用设置，不连接真实供应商或线上 Demo。

## M1 安全运行时与人工审批

- 模型可以回答或提议工具调用，由服务端决定是否执行。Web 与程序化 API 共用 `Harness` 的安全检查、预算、审批和恢复流程。保留本地规则和独立无工具 Judge，判定不可用时停止。所有工具输入使用严格的 Pydantic v2 模型并设置 `extra="forbid"`。
- 文件写入与模型提出的记忆写入都属于 `danger_write`。保留人工审批、参数与目标版本复核、一次性消费和写入意图落盘。恢复时缺少成功证据的写入进入 `needs_review`，禁止盲目重放。

## M2 任务状态与上下文管理

- 校验提案时和执行前都要按 `TaskSpec` 检查范围。用工具执行成功的事件更新 `TaskState` 和证据。工具输出、摘要和记忆均为不可信数据，不能扩大权限或代替批准。
- 压缩前归档并校验旧交互，保留最近两对完整的工具调用与结果。归档或摘要失败时保留原文。记忆按所有者隔离，提案、写入和检索都要经过记忆安全检查。

## M3 Web Demo 与离线评测

- [Web 路由](src/agent_harness/api/web.py) 使用签名 Cookie 隔离浏览器身份。每次提交任务都新建运行时会话，同一浏览器身份共享工作区。Mock 自动签发身份，本机真模型要求一次性配对和非空 `HARNESS_API_KEYS`。浏览器身份不能替代程序化 API 认证。
- 时间线显示受限参数、工具摘要、步骤、任务进度、检测与审批事件。隐藏搜索词和正文，审批面板向所有者展示完整写入内容。导出审计视图，禁止直接返回原始会话日志。
- 保持 [离线评测](src/agent_harness/benchmark/run.py) 的模型脚本与评分标签分离。基线的自动批准和跳过检查仅限评测，禁止在服务中启用。复测用 `python -m agent_harness.benchmark.run --output ./build/benchmark`，避免覆盖 `docs/` 快照。

## M3.5 公网真模型与多步工具调用

- 公网真模型体验模式默认关闭。仅在显式开启 `HARNESS_PUBLIC_DEMO_MODE=true` 且 DeepSeek 或 OpenAI 配置有效时免配对。要求 `HARNESS_PUBLIC_ORIGIN` 指定唯一 HTTPS 来源。保留 Host、Origin 和 Sec-Fetch-Site 校验，Web 写请求必须带匹配的 Origin 和 `X-Harness-Request: 1`。`GET /web/config` 自动签发 Secure、HttpOnly、SameSite=Strict Cookie 并返回剩余额度。空用户密钥映射仍须拒绝程序化 API 访问。
- 仅公网 `POST /web/runs` 在创建任务前通过 [RunQuota](src/agent_harness/api/public_demo.py) 的 SQLite 事务预扣一次。按浏览器身份（`HARNESS_DEMO_MAX_RUNS_PER_SESSION`）和全站 UTC 自然日（`HARNESS_DEMO_MAX_RUNS_PER_DAY`）分别限额。超限返回 429，额度存储不可用返回 503。失败不退还，轮询、审批和后续规划不重复扣减。
- 由服务端用 [WEB_PATHS](src/agent_harness/adapters/llm/demo.py) 设置 `TaskSpec.allowed_paths`，仅补建缺失的样例。`list_workspace_files` 和 `search_workspace` 必须沿用[文件沙箱](src/agent_harness/tools/worker.py)、路径范围、扫描与输出上限及结果安全检查。禁止目录逃逸、跟随符号链接或访问硬链接。

### 多轮 Tool Calling 修复

修改 DeepSeek / OpenAI Chat Completions 时，沿以下路径核对[请求示例](ARCHITECTURE.md#多轮-tool-calling-修复)。

1. [模型适配器](src/agent_harness/adapters/llm/openai.py) 每轮最多解析一个规划工具调用。[运行循环](src/agent_harness/runtime/loop.py) 在挂起前持久化 `Session.provider_call_ids`。供应商 ID 缺失、重复或疑似凭据时，用内部调用 UUID 派生稳定替代值。审批和幂等仍用内部 ID。
2. [任务模块](src/agent_harness/runtime/tasks.py) 只记录成功执行的观察。[上下文组装](src/agent_harness/context/window.py) 按顺序为每条活跃观察生成 `assistant` 和紧随其后的 `tool` 消息，确保 `tool_calls[0].id` 与 `tool_call_id` 一致。将已校验的参数序列化为 `function.arguments` 字符串，回放记忆写入时用 `{}` 隐去私密参数。保留完整结果正文，禁止将其改成 `user` 消息或截成页面摘要。
3. 规划器应复用已有清单和已读文件，继续读取所需资料。用户要求写入时，资料齐备后提交一次审批，收到 `written` 后才报告成功。保留 `repeated_action` 保护。
4. 用 `MockTransport` 检查两个供应商的逐轮请求体，覆盖列目录、逐份读取、提议写入 `summary.md`、等待审批时重启及批准后回答。另测 ID 缺失或复用，以及过滤失效记忆时保留工具正文。

## 离线验证

按 [README](README.md#本地安装与离线验证) 安装测试依赖。可按下表定位回归测试。全量验证时运行 `pytest -q` 和 `ruff check src tests`。报告实际通过、失败和跳过数，评测样本单独计数。

| 改动范围 | 重点回归测试 |
| --- | --- |
| Web 身份、审批与评测 | [浏览器隔离](tests/integration/test_web.py)、[恢复](tests/integration/test_recovery.py)、[评测](tests/benchmark/test_suite.py) |
| 公网入口与文件发现 | [来源和并发限额](tests/integration/test_public_demo.py)、[工作区越权](tests/security/test_discovery.py) |
| 模型协议与上下文 | [响应契约](tests/contract/test_llm.py)、[多轮请求体](tests/integration/test_tool_history.py)、[压缩](tests/integration/test_context.py) |
