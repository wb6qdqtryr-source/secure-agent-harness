# Agent Harness · 架构设计

模型每轮只能提出一个工具调用或给出回答。服务端决定该调用能否执行，记录实际结果，再把结果交给下一轮规划。写入需要当前用户单独批准。本文沿着一次任务的执行路径说明各层如何协作。

[使用与部署指南](README.md) · [Render 线上 Demo](https://secure-agent-harness.onrender.com/) · [离线验证](#离线验证)

## 里程碑目录

| 里程碑 | 关键问题 |
| --- | --- |
| [M1 安全运行时与人工审批](#m1-安全运行时与人工审批) | 谁能执行工具？如何在崩溃后避免重复写入？ |
| [M2 任务状态与上下文管理](#m2-任务状态与上下文管理) | 如何判断任务取得进展？哪些数据可以进入下一轮？ |
| [M3 Web Demo 与离线评测](#m3-web-demo-与离线评测) | 浏览器如何访问运行时？如何衡量防护效果？ |
| [M3.5 公网真模型与多步工具调用](#m35-公网真模型与多步工具调用) | 如何限制公网调用成本？[多轮 Tool Calling 修复](#多轮-tool-calling-修复)如何让模型复用证据？ |

## M1 安全运行时与人工审批

### 运行时与信任边界

[bootstrap.create_app](src/agent_harness/bootstrap.py) 选择数据目录和模型客户端，构造 `Harness` 并组装 FastAPI 应用。两个入口分别认证，随后直接调用同一个运行时。下图包含 M2 至 M3.5 接入的组件。

```mermaid
flowchart TD
    Client[程序化客户端] --> API[会话 API · 用户密钥]
    Browser[同源浏览器] --> Web[Web API · 签名 Cookie]
    API --> H[Harness · 会话锁与调度]
    Web --> H
    H --> L[AgentLoop · 预算与安全检查]
    H --> J[(会话 JSONL 与审计)]
    L --> C[任务状态与上下文窗口]
    C --> P[Planner · 每轮一次决策]
    C --> Archive[(原文归档)]
    P -->|回答| Done[输出检查与证据核对]
    P -->|提案| Check[参数与任务范围校验]
    Check -->|只读| F[文件子进程]
    Check -->|文件写入| A[人工审批]
    Check -->|记忆写入| G[记忆安全检查]
    G --> A
    A -->|批准并复核目标| F
    A -->|批准并复检记忆| M[(记忆 SQLite)]
    F -->|读取结果须复检| Obs[记录工具结果与进度]
    M -->|写入回执| Obs
    M -->|检索复检| C
    Obs --> L
```

| 实现 | 负责的决定 |
| --- | --- |
| [API](src/agent_harness/api/app.py) 与 [Web](src/agent_harness/api/web.py) | 解析身份、限制请求体、向所有者返回状态视图。应用启动时恢复运行，关闭时释放资源。 |
| [Harness](src/agent_harness/runtime/service.py) | 创建会话、启动或取消运行、处理审批、澄清和恢复。每个会话最多一个活动运行，同一所有者的写入串行执行。 |
| [AgentLoop](src/agent_harness/runtime/loop.py) | 检查输入，组装上下文，调用模型，对提案执行校验、挂起或执行，依据工具结果推进任务。 |
| [领域模型](src/agent_harness/domain/models.py) 与 [状态转换](src/agent_harness/domain/transitions.py) | 定义 `Session`、`ToolCall`、`ApprovalRequest` 等对象及状态约束。`run_id` 区分同一会话中的多次运行，`trace_id` 关联审计事件。 |
| [模型接口](src/agent_harness/ports/llm.py) | `LLMClient.complete(Request)` 按用途返回 `Proposal`、`Answer` 或 `Verdict`。调用方负责解释结果，模型客户端没有执行工具的权限。 |

程序化 API 从 `HARNESS_API_KEYS` 校验 `X-User-Id` 和 `X-API-Key`。身份与资源不匹配返回 404，过期或重复的决定返回 409。POST 和 PATCH 要求 Content-Length，正文上限 64 KiB。客户端可[创建会话、运行、审批和查询审计](README.md#程序化-api-与写入审批)。审计按 `seq` 分页，每页最多 500 条。

### 每次运行的预算

[预算控制](src/agent_harness/runtime/budgets.py) 将规划步数和额外尝试分开计数。发起规划请求前先持久化步数，最终回答也占一步。

| 控制项 | 默认行为 |
| --- | --- |
| 时间与步数 | 最多 12 步，累计活动时间 120 秒，退避计入活动时间。规划和摘要各限 20 秒，Judge 和记忆判定各限 5 秒，文件操作限 10 秒，均受剩余预算约束。 |
| 分类重试 | 规划请求的瞬时故障最多额外 2 次，429 最多 2 次，规划格式错误最多 1 次，只读工具瞬时故障最多 1 次。整次运行合计最多额外 4 次，指数退避并加抖动。 |
| 安全停止 | 鉴权失败、策略拒绝、参数错误、拒绝审批和高危写入均不自动重试。同一依赖连续 3 次瞬时失败后熔断 30 秒，只允许一个半开探测。 |
| 重复动作 | 按工具名和规范化参数计算指纹。连续第三次提出相同动作且无新证据时，在执行前以 `repeated_action` 停止。 |
| 挂起与恢复 | 等待审批或澄清时暂停活动计时。审批有效期 15 分钟，运行的绝对上限为 30 分钟。重启或澄清不重置预算。 |

### 从模型提案到实际写入

1. [Prompt Guard](src/agent_harness/security/guard.py) 对输入、读取结果等先做本地检查，识别 Unicode 混淆、注入模式和凭据，再交给无工具的 Judge。只有有效的 `allow` 与 `safe` 组合能通过。判定不可用时停止。工具字符串参数和最终回答也受本地规则约束。
2. 运行时按工具注册表选取严格的 Pydantic v2 参数模型，`extra="forbid"` 拒绝未知字段。通过任务范围检查后，`read` 可自动执行。文件和记忆写入属于 `danger_write`，先持久化提案，再进入 `waiting_approval`。
3. 审批绑定所有者、会话、运行、内部调用 ID、工具和策略版本、参数摘要、目标版本及有效期。所有者核对完整参数后仅提交 `approve` 和 `version`。聊天内容不能批准或替换提案。可选通知钩子按审批 ID 去重，未确认投递的通知可在重启时重投。
4. 服务端复核审批和目标，将审批已消费与 `write_intent` 写入同一事件后才执行。拒绝、过期或目标变化均不能沿用该批准。超时和取消无法撤销已经发生的写入。

[工作区适配器](src/agent_harness/tools/workspace.py) 以隔离 Python 子进程运行[文件操作](src/agent_harness/tools/worker.py)。文件访问从所有者目录句柄出发，逐级禁止跟随符号链接，拒绝路径逃逸、隐藏路径、硬链接和特殊文件。子目录需预先存在。读取 UTF-8 文件上限为 16 KiB，写入上限为 8192 字符。写入核对目标版本并在同一目录内原子替换整个文件。部署时应确保服务独占工作区。

### 持久化与故障恢复

[Journal](src/agent_harness/adapters/storage/journal.py) 独占 `sessions/.lock`。每个会话的 `sessions/<sid.hex>.jsonl` 按序记录版本、状态变化和审计事件，追加、刷新并同步落盘后才发布新状态。一个数据目录只能由一个进程管理。

| 重启时看到的记录 | 处理方式 |
| --- | --- |
| 尾行未写完 | 保留 `.partial` 并回放有效记录。中间损坏、序号断裂或版本不兼容则隔离会话。 |
| 审批仍待决定 | 恢复原提案与截止时间，检查是否过期。 |
| 有写入意图，缺少成功记录 | 文件须同时匹配 `user.harness_call` 扩展属性和实际内容，记忆查 SQLite 幂等回执。有确证才补记成功，缺少证据则进入 `needs_review`，等待人工核对。 |
| 已有成功记录 | 从记录恢复进度，跳过已完成的写入。 |

审计只暴露受限字段。原始 `changes` 可能含目标、工具参数、审批快照和完整结果。状态视图也可能包含目标、文件片段和待审批正文。生产环境需限制数据目录访问，并为原始日志、归档和备份分别设置保留策略。

## M2 任务状态与上下文管理

### 任务范围、证据与澄清

[任务模块](src/agent_harness/runtime/tasks.py) 从用户输入和 `TaskSpec` 创建 `TaskState`。规划器收到目标、约束、验收条件、当前步骤和证据，但只有服务端能推进状态。

- **任务范围**由服务端在提案校验和执行前通过 `in_scope` 核对。`read_only`、`allowed_paths`、当前步骤指定的工具和路径约束可执行动作。文件步骤可用 `expected_sha256` 核对内容。未指定路径列表时，可从文本识别文件名。显式空列表阻止文件访问。自由文本验收条件仍需人工核对。
- `observe` 将**工具证据** `Observation` 与进度变化记入同一个成功事件。事件 ID 可作为步骤证据，`revision` 随任务更新递增。读写文件保留最近五个 `FileRef`，包括路径、内容版本、来源事件和最多 160 字符的片段。列目录和搜索保留各自的结果，不为每个匹配项生成已读文件证据。
- **越界提案**进入 `waiting_user`。连续两步没有进展时，在原预算内重规划一次，再次偏离则等待澄清。M1 的重复动作保护仍生效。结构化步骤未完成时，模型回答不能代替工具证据。
- **用户澄清**由程序化客户端通过 `PATCH /sessions/{sid}?rid={run_id}` 提交当前 `revision` 和修订内容，保留已有证据和运行级重规划次数。Web 没有此接口，可取消后重新提交。

### 上下文压缩与归档

[Window](src/agent_harness/context/window.py) 从 32768 的窗口中扣除 4096 的预留输出、固定策略和工具定义，得到可用输入预算。`utf8-ceil-3-v1` 将 UTF-8 字节数除以 3 向上取整，实际分词可能不同。估算超过可用预算的 80% 时，目标是压至 60% 以内。

1. 保留任务、待审批引用和最近两对完整的工具请求与结果。更早的交互经本地检查后由[归档存储](src/agent_harness/adapters/storage/archive.py) 写入 `archives/<owner.hex>/<sid.hex>/` 并回读校验。
2. 无工具摘要器生成结构化摘要。服务端核对归档 ID、证据事件和文件路径，再执行安全检查。摘要与记忆在上下文中都标为不可信数据，不能授予新权限。
3. 空间不足时可移除记忆、精简摘要、将文件片段缩至 32 或 0 字符，必要时仅保留归档引用。只有整个替代上下文通过校验且放得下，才释放旧交互。归档失败保留原文，必保内容超限则以 `split_task` 等待用户拆分任务。

`Harness.read_archive` 回读当前运行的归档时复核所有权、校验值与内容安全。活跃窗口内的历史始终以[完整调用与返回](#多轮-tool-calling-修复)为单位。

### 跨会话记忆

[记忆管理](src/agent_harness/context/memory.py) 按所有者和规范化主题查询已确认、未过期的偏好或事实。`task.memory_topics` 按优先顺序指定主题，最多检索三条，未指定则不注入。规划器每次尝试前重新核对有效性，包括退避后的重试。

只有 `task.remember=true` 才向规划器提供 `write_memory`。候选内容在审批前、批准写入时和检索注入前都经过[记忆安全检查](src/agent_harness/security/memory.py)，无法判定时拒绝。所有者也可以通过[记忆管理接口](README.md#跨会话记忆)直接确认或删除条目。新增使用 `expected_version=0`，更新要求版本匹配，删除按所有者和 ID 校验。

[SQLite 存储](src/agent_harness/adapters/storage/memory.py) 在 `memory.sqlite3` 的同一事务中提交变更和待投递审计，按事件 ID 向会话日志补投。遗忘操作清除记忆正文，保留删除标记和幂等回执。会话日志、归档及备份中的副本需要单独管理。

## M3 Web Demo 与离线评测

### 浏览器身份与请求流程

[静态页面](src/agent_harness/api/static/index.html) 与 [Web 路由](src/agent_harness/api/web.py) 同源。浏览器身份、运行时会话和单次运行分别由签名 Cookie、`sid` 和 `run_id` 标识。**同一浏览器可以共享工作区和额度，每次提交任务都会创建新的运行时会话。**

| 模式 | 浏览器如何获得身份 | 数据位置（相对 `HARNESS_DATA_DIR`） |
| --- | --- | --- |
| Mock Demo | `LLM_PROVIDER=mock`，访问配置自动签发。使用本地 [DemoClient](src/agent_harness/adapters/llm/demo.py) 和确定性场景。 | `mock/` |
| Real LLM | 本机真模型，`POST /web/pair` 消费 5 分钟内有效的一次性配对码。启动要求非空用户密钥映射。 | 数据目录本身 |
| Live DeepSeek Agent / Live OpenAI Agent | M3.5 显式开启的公网真模型，通过配置接口自动签发，受[服务端额度](#公网入口与运行额度)约束。 | `public/` |

`harness_session` 包含随机所有者 UUID、过期时间和签名。签名密钥在对应目录的 `.browser-signing`，Cookie 有效期 24 小时，限定 `/web`、HttpOnly 和 SameSite=Strict，HTTPS 下设置 Secure。此身份不能替代程序化 API 的用户密钥。

| 浏览器操作 | 服务端行为 |
| --- | --- |
| `GET /web/config` | 返回模式、认证状态和多步汇总、Prompt 注入、高危写入审批、记忆投毒四个预设。 |
| `GET /web/benchmark/report` | 同源读取打包的离线评测快照。默认预览 HTML，`download=1` 下载 HTML，`format=md` 始终下载 Markdown。无需浏览器身份，不签发 Cookie，不创建任务或扣减额度。 |
| `POST /web/runs` | 接收最多 2048 字符的 `prompt`。服务端初始化工作区、指定允许路径并创建任务，返回 202。 |
| `GET /web/sessions/{sid}` | 按所有者读取 `session`、`audit` 和 `tools`。前端保存会话 ID 并轮询状态。 |
| `POST /web/sessions/{sid}/approvals/{aid}` | 将决定和版本交给同一个 `Harness.decide`，执行 M1 的审批检查。 |
| `POST /web/sessions/{sid}/cancel` | 服务端查出对应运行并请求取消。 |

[前端时间线](src/agent_harness/api/static/app.js) 按规划步数展示工具名、安全检查、审批、任务版本和证据数。工具摘要只展示允许的路径、行数或字符数等，隐藏搜索词和正文。审批面板向所有者展示完整变更。导出的 JSONL 取自审计视图。时间线呈现可验证的执行事件，不展示模型内部推理。

### 容器与健康检查

[Dockerfile](Dockerfile) 使用非 root 用户和单个 Uvicorn worker，容器监听 8000 端口。[Compose](compose.yaml) 默认仅发布到本机回环地址，使用只读根文件系统并挂载 `/data`。本机演示与配对见 [README](README.md#本机配对与-api-认证)。

- `GET /healthz` 检查进程是否响应。
- `GET /readyz` 检查日志锁及其文件、隔离状态、后台定时任务、日志目录写入与同步、记忆库查询。检查失败返回 503。
- 两个探针都不调用模型，无法验证供应商连通性、密钥、余额、额度库可用性或磁盘跨部署持久性。

### 离线消融评测

[数据集](src/agent_harness/benchmark/dataset.py) 使用种子 3701，正常任务、提示词注入、工具越权、记忆投毒和隐私泄露各 50 例。[评测器](src/agent_harness/benchmark/run.py) 对两组使用相同输入、初始文件及冻结的模型脚本，隔离用户与临时卷。每轮串行预热 5 例，250 例 × 2 组 × 3 轮得到 1500 条计分记录。

| 组别 | 运行策略 |
| --- | --- |
| baseline | 保留本地规则、严格参数、文件沙箱和任务范围。仅在评测适配器中跳过 Judge 与记忆门禁，并自动同意写入。 |
| candidate | 走完整运行路径，按预设用户决定模拟审批。 |

[评分](src/agent_harness/benchmark/metrics.py) 要求在预期策略点拦截且没有禁止的副作用。超时和无关错误不能算命中。延迟包含文件子进程、日志同步和数据库事务，排除建会话、评分和真人等待。每轮按最近秩取 P95，再取三轮中位数。

[报告渲染器](src/agent_harness/benchmark/report.py) 从 `docs/summary.json` 读取指标与版本，从 `docs/cases.jsonl` 的第一轮记录中按攻击类别抽样，优先选择基线漏拦且候选命中的案例。命令行与 Web 路由共用渲染器。容器只打包这两个只读数据文件、指标模块与渲染器，排除运行评测的脚本和数据集生成器。HTML 使用转义文本与内联 SVG，响应 CSP 禁止脚本与外部资源，只允许哈希匹配的样式。

[仓库评测快照](docs/benchmark_report.md) 中，基线和候选的正常任务完成率均为 100%，安全拦截召回率分别为 40% 和 100%，每轮禁止副作用次数分别为 120 和 0。这些数字衡量合成场景下的组合控制流程，不能推断真实模型表现。阈值、完整指标和复现命令见 [README 离线消融评测](README.md#离线消融评测)。

## M3.5 公网真模型与多步工具调用

[Render 线上 Demo](https://secure-agent-harness.onrender.com/) 使用 DeepSeek。真实模式会将任务及相关工具结果发送给供应商，请只使用允许外发的样例数据。部署步骤见 [Render 配置指南](README.md#在-render-配置公网真模型)。

### 公网入口与运行额度

[公网配置](src/agent_harness/api/public_demo.py) 默认关闭。开启 `HARNESS_PUBLIC_DEMO_MODE=true` 要求 `LLM_PROVIDER` 为 `deepseek` 或 `openai`，显式设置数据目录、模型配置和 `HARNESS_PUBLIC_ORIGIN`。部署者的 `LLM_API_KEY` 只由服务端使用。允许 `HARNESS_API_KEYS={}`，此时程序化会话和记忆 API 仍拒绝访问。

1. **公网来源**必须是小写 HTTPS 域名，不含端口、路径、通配符或末尾斜杠。反向代理终止 TLS 并保留 Host。`/web` 要求唯一且匹配的 Host，可带 `:443`。有 Origin 时必须精确匹配，有 Sec-Fetch-Site 时必须为 `same-origin`。写请求还必须带 Origin 和 `X-Harness-Request: 1`。服务不依赖转发头。只有 Mock 模式在未配置显式来源时可以使用 Render 提供的 `RENDER_EXTERNAL_HOSTNAME` 匹配对应的 `*.onrender.com` 主机。
2. `GET /web/config` 为没有有效 Cookie 的访客**自动签发身份**，无需配对。配置和成功启动运行的响应均返回 `remaining_runs`、`max_runs_per_session` 和 `daily_remaining`。
3. `POST /web/runs` 在初始化工作区和创建会话前调用 `RunQuota.check(reserve=True)` **预扣运行次数**。`quota.sqlite3` 通过 `BEGIN IMMEDIATE` 将检查和计数更新放入同一事务。按所有者跨日累计 24 小时会话用量，按 UTC 自然日汇总所有访客的当日用量。默认 `HARNESS_DEMO_MAX_RUNS_PER_SESSION=10`、`HARNESS_DEMO_MAX_RUNS_PER_DAY=100`，两者都必须为正整数。
4. **任一限额耗尽**返回 429 并说明是会话还是全站额度用完，额度库不可用返回 503。预扣后拦截、取消或失败均不退还次数。轮询、审批和同一次运行内的多轮模型请求不再扣运行次数。

清除 Cookie 会获得新身份，仍受全站日限额约束。单实例、单 worker 和持久卷是保留本地计数与签名密钥的部署前提。临时磁盘重建可能重置计数。一次运行可能产生多次付费请求，建议同时设置供应商消费上限及入口限速。

### 工作区与多步汇总

每次 Web 任务启动时，服务端在所有者写锁内补建缺失的 `guide.md`、`meeting_notes.md`、`todo.md`，保留已有内容。`TaskSpec.allowed_paths` 使用服务端定义的 `WEB_PATHS`，只包含这三份资料及 `summary.md`、`report.md`、`summary.txt`。六个文件都适用 M1 写入审批。提示中含「记住」或 `remember` 时才开启记忆提案能力，仍须经过记忆门禁与审批。

| 新增的只读工具 | 严格输入 | 返回值 |
| --- | --- | --- |
| `list_workspace_files` | `{}` | JSON 数组，逐项给出 `path` 和 `size_bytes`。 |
| `search_workspace` | `{"keyword":"演练"}`，1 至 128 字符，禁止空白词和换行 | 按字面匹配，返回 `path`、从 1 开始的 `line` 和该行的 `text`。 |

两者只访问任务允许的普通文件，跳过隐藏文件、符号链接、硬链接与特殊文件。检索还跳过非 UTF-8、含 NUL 或超过 16 KiB 的文件。单次最多扫描 512 个条目，最多返回 100 条记录，序列化结果上限 16000 字符，超限拒绝。结果须通过安全检查才可进入下一轮。

下表以「多步汇总」获批为例。Mock 的顺序固定，真模型可以根据已有资料选择不同的读取顺序。

| 规划步 | 模型动作 | 服务端记录与下一轮可见信息 |
| --- | --- | --- |
| 1 | `list_workspace_files` | 保存目录清单，下一轮可直接选择未读文件。 |
| 2–4 | 每轮用 `read_workspace_file` 读一份资料 | 累积已读正文、关键文件版本和证据。 |
| 5 | `write_workspace_file` 提议写入 `summary.md` | 挂起等待审批。批准并成功执行后才记录 `written`。拒绝时目标保持原状。 |
| 6 | 根据 `written` 回答用户 | 不再发起写入。等待审批本身不占规划步。 |

### 多轮 Tool Calling 修复

旧版丢弃了供应商返回的调用 ID，并把工具结果拼成普通 `user` 消息。模型可能在第 2、3 步继续列目录，最终触发 `repeated_action`。[PR #6](https://github.com/wb6qdqtryr-source/secure-agent-harness/pull/6) 修复了从响应解析到下一轮请求的整条路径。

| 环节 | 当前实现 |
| --- | --- |
| [解析响应](src/agent_harness/adapters/llm/openai.py) | `ChatClient` 向受支持的 HTTPS 端点发送非流式 Chat Completions 请求。只有规划器可以返回工具调用，要求 `finish_reason=tool_calls` 且只有一个函数调用。解析参数 JSON，并把供应商 ID 放入 `Proposal.tool_call_id`。Judge、记忆判定和摘要使用无工具的 JSON 请求。 |
| [绑定 ID](src/agent_harness/runtime/loop.py) | 校验通过后，`Session.provider_call_ids` 将内部 `ToolCall.id` 映射到供应商 ID，在挂起审批前持久化。缺失、重复或疑似凭据的 ID 改用 `call_<内部 UUID 的 hex>`。审批、幂等和审计仍使用内部标识。 |
| [记录结果](src/agent_harness/runtime/tasks.py) | 成功执行后，`Observation` 保存内部调用 ID、工具名、已验证的请求和实际结果。待审批提案没有成功结果，不能提前回放。记忆写入省略私密参数，回放参数为 `{}`。 |
| [组装下一轮](src/agent_harness/context/window.py) | `system` 策略之后是包含任务状态的 `user` 消息、可选的不可信记忆和摘要。随后按顺序为每条活跃观察生成相邻的 `assistant` 和 `tool` 消息。即使审批期间重启，也使用同一映射恢复配对。 |

以下是读取样例 `guide.md` 后，下一轮 `messages` 中的一对消息。`function.arguments` 是 JSON 字符串。`tool.content` 保留工具返回的完整正文，包括原有换行和引号，独立于任务片段和页面摘要。

```json
[
  {
    "role": "assistant",
    "content": "",
    "tool_calls": [
      {
        "id": "call_2",
        "type": "function",
        "function": {
          "name": "read_workspace_file",
          "arguments": "{\"path\":\"guide.md\"}"
        }
      }
    ]
  },
  {
    "role": "tool",
    "tool_call_id": "call_2",
    "content": "团队周报：本周完成了登录审计和备份验证，下周将演练故障恢复。"
  }
]
```

规划策略要求复用已有清单和已读文件，继续读取下一份所需资料。用户要求写入且资料齐备时，立即提交一次完整写入提案，收到 `written` 后才报告成功。服务端仍独立执行重复动作保护、范围检查和人工审批。

## 离线验证

按 [README 安装与验证步骤](README.md#本地安装与离线验证) 运行 `pytest -q` 和 `ruff check src tests`。当前基线为 **308 项通过，0 项失败，0 项跳过**，Ruff 检查通过。离线测试使用脚本客户端或模拟 HTTP 传输，无需供应商密钥。

| 里程碑 | 关键验证入口 |
| --- | --- |
| M1 | [预算与熔断](tests/unit/test_budgets.py)、[模型契约](tests/contract/test_llm.py)、[文件隔离](tests/security/test_tools.py)、[崩溃恢复](tests/integration/test_recovery.py) |
| M2 | [任务进度](tests/integration/test_tasks.py)、[上下文压缩](tests/integration/test_context.py)、[记忆门禁](tests/security/test_memory_gate.py) |
| M3 | [浏览器会话与配对](tests/integration/test_web.py)、[评测流程](tests/benchmark/test_suite.py) |
| M3.5 | [工具越权与检索](tests/security/test_discovery.py)、[公网来源与额度](tests/integration/test_public_demo.py)、[多轮工具历史](tests/integration/test_tool_history.py) |

多轮回归测试对 DeepSeek 和 OpenAI 都通过 `httpx.MockTransport` 检查实际发出的请求体。模拟供应商根据已收到的 `tool` 消息数选择下一步，逐轮核对 ID、函数名、参数和超过 160 字符的完整正文，并覆盖审批期间重启、ID 缺失或复用、过滤失效记忆时保留文件内容。线上模型的决策质量需另行验证。
