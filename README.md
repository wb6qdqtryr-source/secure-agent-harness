# Security-First Personal Agent Harness · M2

Python 3.11+、FastAPI、Pydantic v2、asyncio。支持单进程服务、文件读写审批、JSONL 恢复、长任务、结构化压缩和 SQLite 记忆。文件工具面向 Linux 和 macOS。架构与阶段目标见 [ARCHITECTURE.md](ARCHITECTURE.md)。

## 安装与离线验证

在仓库根目录使用 Bash 执行以下命令。首次安装需要可用的包源或预先准备的 wheel 包。仓库用 `pyproject.toml` 声明依赖范围，`constraints-test.txt` 记录本轮 Linux / Python 3.12 测试环境的依赖版本。

```bash
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -e '.[test]' -c constraints-test.txt ruff
pytest -q
ruff check src tests
```

依赖装好后，测试不需要服务进程、API Key 或外网。pytest-socket 禁止网络套接字，仅允许事件循环所需的 Unix socket。测试额外阻断 DNS，使用 ScriptedFakeLLM、HTTPX MockTransport、ASGITransport、虚拟时钟和临时数据目录。文件边界与崩溃恢复测试会运行真实的受限文件子进程。

## 本地启动

服务只读取进程环境，变量见 [.env.example](.env.example)。以下示例为本次终端会话生成独立的用户 UUID 和服务访问密钥。需要跨重启复用数据时，请在安全的密钥管理器中保留用户 UUID 和对应密钥。不要将凭据写入仓库、URL 或日志。

```bash
export USER_ID="$(python -c 'import uuid; print(uuid.uuid4())')"
export USER_KEY="$(python -c 'import secrets; print(secrets.token_urlsafe(32))')"
export HARNESS_API_KEYS="$(python -c 'import json, os; print(json.dumps({os.environ["USER_ID"]: os.environ["USER_KEY"]}))')"
export HARNESS_DATA_DIR="$PWD/.harness"
export LLM_PROVIDER=openai
export LLM_BASE_URL=https://api.openai.com/v1
export LLM_MODEL=gpt-4o-mini
read -rsp 'LLM API key: ' LLM_API_KEY
export LLM_API_KEY
printf '\n'
uvicorn agent_harness.bootstrap:create_app --factory --host 127.0.0.1 --port 8000 --workers 1 --no-access-log
```

使用 DeepSeek 时将 `LLM_PROVIDER` 设为 `deepseek`，`LLM_BASE_URL` 设为 `https://api.deepseek.com/v1`，`LLM_MODEL` 替换为账号可用且支持工具调用的模型。可选 `JUDGE_MODEL` 需支持 JSON 输出，默认与规划器同型号。Judge 始终独立请求且不携带工具。真实模式会向选定的服务商发送通过本地检查的输入与工具观察，可能产生费用。请仅使用允许外发的数据。

`HARNESS_API_KEYS` 是 UUID 到独立随机密钥的 JSON 对象，每个密钥至少 24 个可打印 ASCII 字符。它与供应商的 `LLM_API_KEY` 分开管理。所有业务接口都要求 `X-User-Id` 与 `X-API-Key` 配对。服务只监听本机，对外暴露前在受信代理配置 TLS、限流和日志脱敏。

## 一次写入审批

在本地使用 [FastAPI 接口文档](http://127.0.0.1:8000/docs) 或 API 客户端调用下表接口。POST 请求须携带 Content-Length，正文上限 64 KiB。空请求体可发送 `{}`。

| 操作 | 方法与路径 | 请求与预期结果 |
| --- | --- | --- |
| 创建会话 | `POST /sessions` | 保存返回的 `id`，即下文的 `sid`。 |
| 启动运行 | `POST /sessions/{sid}/runs` | `{"prompt":"请用 write_workspace_file 将 hello 写入 notes.txt"}`。返回运行标识 `run_id`。 |
| 查询状态 | `GET /sessions/{sid}` | 轮询直到终态或 `waiting_approval`。核对 `approval.args`、目标版本与截止时间，取出 `approval.id` 和 `approval.version`。 |
| 提交决定 | `POST /sessions/{sid}/approvals/{aid}` | `{"approve":true,"version":1}`。拒绝时将 approve 设为 false。使用查询返回的版本，禁止提交替换参数。重复或失效请求返回 409。 |
| 取消 | `POST /sessions/{sid}/runs/{rid}/cancel` | 使用准确的 run_id。取消不能撤销已经发生的写入。 |
| 查看审计 | `GET /sessions/{sid}/audit?after=0` | 按 seq 排序，每页最多 500 条，下一页传入上一页最后一个 seq。用 trace_id 关联同一次运行。 |

写入审批默认 15 分钟过期，整个运行最长 30 分钟，累计活动预算 120 秒。可通过 `Harness(notify=...)` 注入异步通知钩子。通知接收端按审批 ID 去重，投递失败或回执未落盘时重启会重投。默认通过状态接口查询。

## 数据与恢复

- 使用服务账号独占的本地目录，确保可信的父目录和文件系统权限。每个用户的工具目录为 `$HARNESS_DATA_DIR/workspaces/<UUID>/`，仅支持 UTF-8 普通文件。子目录须预先创建。禁止隐藏路径、符号链接、硬链接和目录逃逸。读取上限 16 KiB，写入上限 8192 字符。写入会替换整个文件，文件权限为 0600。避免其他进程同时修改工作区。
- `sessions/<会话UUID去掉连字符>.jsonl` 中的 `changes` 保存恢复需要的任务文本、通过检查的观察和工具参数，`audit` 仅包含受限字段。原始 JSONL 仍可能有私人业务信息。请限制访问、启用磁盘加密并设置备份和保留期限，审计查看者只使用审计接口。
- 进程独占数据目录。重启会修复未结束的尾行并保留 `.partial`，隔离损坏或版本不兼容的会话。遇到存储失败时先检查磁盘与备份，再重新启动。恢复只在扩展属性中的调用 ID 和文件内容均匹配时补记成功。若文件系统不支持扩展属性或缺乏证据，未确认写入进入 `needs_review`，不会重放。需运维人员核对实际文件和审计轨迹，未提供强制解除接口。

## M2 任务与上下文

原有 `{"prompt":"..."}` 请求继续可用。需要明确限制资源或检查结果时，在启动运行的请求中附加 `task`。例如，先读输入，再经审批写报告。

```json
{
  "prompt": "读取资料并写报告",
  "task": {
    "constraints": ["仅使用所列文件"],
    "allowed_paths": ["input.txt", "report.txt"],
    "success_criteria": ["写出 report.txt"],
    "steps": [
      {"goal":"取证","tool":"read_workspace_file","path":"input.txt"},
      {"goal":"生成报告","tool":"write_workspace_file","path":"report.txt"}
    ]
  }
}
```

- `read_only`、`allowed_paths`、当前步骤的工具和路径构成可执行限制。文件步骤可附加 `expected_sha256`，取 UTF-8 内容的 SHA-256 小写十六进制值。自由文本的文件名和只读意图按规则识别，任意自然语言验收条件仍需人工核对。成功工具事件是进展证据，模型回答不能替代结构化步骤。
- 规划沿用 12 步和 120 秒活动时间。越界提案进入 `waiting_user`。连续两步无新进展后仅重规划一次，再次漂移等待澄清。M1 的第三次相同无证据动作仍直接终止。等待期间可用 `PATCH /sessions/{sid}?rid={run_id}` 提交 `{"revision":3,"prompt":"用户确认的新目标"}`。从状态接口取当前 `task_state.revision`，可省略 prompt 或显式提交完整替代 task。等待不重置预算，30 分钟绝对上限继续生效。
- `Window` 默认窗口 32768、预留输出 4096，另扣固定策略和工具定义。计数器 `utf8-ceil-3-v1` 按 UTF-8 字节数除以 3 向上取整，实际供应商分词可能不同。超过 80% 才压缩，目标为可用输入的 60% 以内。保留最近两对工具交互、任务、审批引用和最近五个文件引用。空间不足时先缩小片段，必要时仅引用摘要，仍放不下则暂停拆分。
- 清洗后的原始交互按范围写入 `archives/<用户>/<会话>/`。校验通过后才调用无工具摘要器，摘要通过结构、引用和两层检测后才替换活动记录。归档失败保留原文并暂停。通过 `Harness.read_archive(owner, sid, archive_id)` 回读当前运行的归档会复核所有权、校验值及内容安全。
- 可用 `SUMMARY_MODEL` 和 `MEMORY_MODEL` 分别选择摘要与记忆判定模型，默认复用规划和 Judge 的型号。真实模式会向供应商发送相关数据，使用前确认数据允许外发。离线测试使用注入的脚本客户端。

## M2 记忆管理

管理接口文档在 `/memory/docs`，沿用会话接口的认证头。只保存用户确认的偏好或事实。主题按 NFKC、大小写折叠和空白规范化。读取和写入都要经过本地规则及独立的无工具语义判定，无法判定时禁止使用。

| 请求 | 行为 |
| --- | --- |
| `GET /memory/items` | 查看自己的有效条目、ID、版本和来源。管理视图与模型检索分开。 |
| `POST /memory/items?sid={sid}` | 在自己的会话直接确认，例如 `{"topic":"theme","kind":"preference","content":"深蓝色","expected_version":0}`。新增用 0，更新用当前版本。可选 `ttl_days`，范围 1 至 3650。冲突或拒绝返回 409。 |
| `DELETE /memory/items/{id}` | 按所有者和 ID 遗忘，删除无需判定正文。目标不存在或不属于当前用户返回 404。 |

运行请求的 `task.memory_topics` 按相关性从高到低列出主题，最多检索三条，不指定则不注入。只有 `task.remember=true` 才向规划器开放 `write_memory`。模型提案必须再经本人审批，审批不会由工具结果、摘要或记忆自动授予。

`memory.sqlite3` 的变更与待投递审计在同一事务提交，按事件 ID 向 JSONL 补投。删除清除记忆正文和索引，留下不含正文的删除标记及幂等回执。会话 JSONL、归档和备份有独立保留周期，可能包含原始请求及审批快照，删除记忆不会清除这些副本。部署者应分别配置保留与清理策略。
