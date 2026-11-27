# 模块结构与接口

采用分层的模块化单体：同一进程内通过 Python `Protocol` 接口调用，浏览器通过 JSON HTTP API 调用服务。保留单个 SQLite 数据库和标准库运行方式，后续更换数据库或模型时无需改写业务流程。

```text
SLAI/
├── catalog/                房间、员工、设备、按设备分类的故障、schemas/ 数据字典
├── rules/                  安全、排查、派单参数（JSON）
├── maintenance_agent/      对话工作流、工具、提示词、模型接入、旧命令转发
├── maintenance/
│   ├── domain/             业务模型、规则执行、派单评分
│   ├── services/           报修与认证服务
│   └── ports.py            仓储、密码和模型提取接口
├── storage/                CSV 目录读取、SQLite 适配器、账号初始化
├── web/                    HTTP 入口、静态资源、三种角色的界面
├── cli/                    命令行报修和离线验证
├── data/                   原型当前使用的本地运行数据
├── tests/
└── docs/
```

房间、员工和设备数据由存储适配器装入当前演示库，故障目录供助手和住户界面共同读取。规则修改后重启生效。字段定义见[存量数据字典](../catalog/schemas/README.md)。

实训阶段再确定增量数据的存储介质和格式。如果每张工单对应一个文件，建议使用 `data/incremental/YYYY/MM/DD/<住户ID或房间ID>_<工单号>`。日期取创建日期，示例为 `data/incremental/2026/11/28/302_T-00123`。当前原型继续使用已有数据库，增量路径仅作命名约定。

## 调用关系

```mermaid
flowchart LR
    UI[住户 / 员工网页] --> HTTP[HTTP 路由与会话校验]
    HTTP --> Auth[AuthService]
    HTTP --> Service[MaintenanceService]
    Auth --> Accounts[AccountRepository / PasswordHasher]
    Service --> Workflow[Workflow / Tools]
    Service --> Conversations[ConversationRepository]
    Service --> Repairs[MaintenanceRepository]
    Workflow --> Repairs
    Workflow --> Extractor[ReportExtractor]
    Accounts --> SQLite[SQLite / PBKDF2 实现]
    Conversations --> SQLite
    Repairs --> SQLite
    Extractor --> Models[OpenAI / DeepSeek / 离线演示]
```

`maintenance/ports.py` 定义模块契约。`maintenance/services/` 只依赖领域模型和接口，不编写 SQL，不依赖具体 SQLite、HTTP 或模型 SDK。`web/server.py` 是组装入口，将实际实现注入应用服务：

```python
application = MaintenanceService(
    db,                         # 实现 MaintenanceRepository
    SQLiteConversations(db),    # 实现 ConversationRepository
    agent,                      # 实现 ReportExtractor
    provider,
)
auth = AuthService(SQLiteAccounts(db), PBKDF2Passwords())
```

新增模型只需实现 `extract(messages) -> Report`；新增存储实现需满足对应 Repository 接口。工作流收到的存储异常统一为 `StorageError`，无需识别数据库驱动的异常类型。接口是进程内的类型契约，不增加模块间 HTTP 网络调用。

## 登录入口与权限

| 入口 / 工作台 | 允许角色 | 数据及操作范围 |
| --- | --- | --- |
| `/resident/login` → `/resident/app` | 住户 | 账号绑定房号的工单；本人账号的报修会话；发起报修、结束报修 |
| `/staff/login` → `/staff/technician` | 维修工 | 当前分配给本人的工单；接单、开工、维修记录、完工、退单 |
| `/staff/login` → `/staff/admin` | 管理员 | 人工复核事项的派单与关单，全部工单、日志、数据分析与 CSV 导出 |

这些是同一服务下不同路径的网址，不是三个公网域名。角色来自账号记录，前端不提供角色、房号或维修工身份切换器。旧的 `/#admin` 等 hash 入口和 `/api/*` 匿名接口已关闭。CLI 保留为可信本机管理工具。

住户以绑定房号为工单可见范围，因此同一房号的合法账号可查看该房号工单；聊天历史额外按账号隔离。迁移的旧工单保留并按房号可见，旧匿名会话不会自动归属任何新账号。

## HTTP 接口

将下表的 `{portal}` 替换为 `resident` 或 `staff`。服务端根据该路径选择对应的会话 Cookie。

| 方法 | 路径 | 请求 / 结果 |
| --- | --- | --- |
| POST | `/{portal}/api/login` | `username`、`password`；返回账号公开信息、CSRF token，并设置会话 Cookie |
| GET | `/{portal}/api/session` | 返回当前账号、CSRF token 和会话过期时间 |
| POST | `/{portal}/api/logout` | 撤销当前入口会话，删除 Cookie |
| GET | `/{portal}/api/snapshot` | 返回已按账号权限过滤的工单、事件、房号、人员及字典，住户另可查看本房设备及适用故障 |
| POST | `/resident/api/chat` | `message`，可选 `conversation_id` 和确认派单的 `device_id`；房号从登录账号读取 |
| GET | `/resident/api/conversation?id=...` | 读取当前账号所有的会话 |
| POST | `/{portal}/api/action` | `ticket_id`、`action`，可选 `note`、`completed_at`；操作身份从会话读取 |

写操作（登录除外）必须携带 `Content-Type: application/json` 及 `X-CSRF-Token`。工单操作示例：

```json
{
  "ticket_id": "T-xxxxxxxxxxxx",
  "action": "resolve",
  "note": "已清洗滤网并完成制冷测试",
  "completed_at": "2026-11-28T08:20:00+08:00"
}
```

住户仅允许 `cancel`。管理员复核操作使用 `review_id`、`note` 和 `review_dispatch` 或 `review_close`；派单时指定 `device` 专业，可设置 `urgent`。维修工可填写原因执行 `hold`，通过 `resume` 恢复。维修工允许 `accept`、`start`、`note`、`resolve`、`return`；退单必选 return_reason（misclassified、outside_skill 或 other），note 可提供现场补充。首次退单复判使用住户原文和维修工反馈，第二次直接转人工。复核派单可传 assignee 指定合格维修工，派单完成后服务端拒绝退回。完工必须填写维修记录。完工时间不能早于开工时间，也不能晚于当前时间。数据库在事务内再次验证工单状态与当前负责人，防止并发操作和改派后使用旧页面提交。

会话 Cookie 分别为 `slai_resident_session`（`Path=/resident`）和 `slai_staff_session`（`Path=/staff`）。它们采用 `HttpOnly`、`SameSite=Strict` 和 12 小时固定有效期，数据库仅保存随机会话 token 的 SHA-256 哈希。密码采用带随机盐的 PBKDF2-SHA256。错误凭证、入口不匹配、会话失效返回 401，越权和 CSRF 校验失败返回 403，登录失败限流返回 429，业务字段或状态不合法返回 400。

## 验证方式

```bash
python3 -m maintenance_agent.evaluate
python3 -m unittest discover -s tests -p 'test_*.py' -v
```

测试使用独立临时数据库。HTTP 集成测试启动随机空闲端口的回环服务，覆盖登录入口、Cookie、角色与数据隔离、CSRF、会话归属、退出、工单流程和静态文件访问范围，不调用真实模型接口。
