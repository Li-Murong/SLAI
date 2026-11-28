# SQLite 与文件档案

下列价格、时间和台账内容均为模拟数据。SQLite 暂存原图及结构化事实，用于在文件归档失败后重放。

| 表 | 权威字段或约束 |
|---|---|
| `units`、`device_types`、`device_models`、`unit_devices`、`warranties` | 房间、设备、购置成本、保修覆盖区间及排除条件 |
| `repair_prices` | 价格标识、设备或型号匹配、故障、整数分价格、诊断和维修工时、生效期 |
| `technicians`、`technician_skills` | 编号、专业资质、保修资格。V1 的 ETA、负载和在岗字段保留用于兼容读取旧数据 |
| `technician_queue` | `queue_item_id`、人员、工单、任务类型、序号、优先级、预估与覆盖工时、开工/结束、累计工作秒数、本次运行起点、状态和更新时间 |
| `assignments` | 各次分配结果，退单记录作为排除条件 |
| `tickets`、`reviews` | 工单归属、人工接管、当前责任、诊断、问询快照、群体事件、原始工单及升级证据 |
| `assessments`、`quotes` | 责任与报价版本、证据、规则、金额、确认身份、时间和消息 |
| `web_conversations`、`web_chat_requests` | 角色归属的会话 JSON、累计问询进度、消息幂等键 |
| `fault_reports`、`group_incidents`、`incident_reports` | 早期报告、有效性、楼栋和类别、活跃事件及工单映射 |
| `ticket_messages`、`ticket_images`、`events`、`audit_pending` | 对话、图片、业务事件、待归档工单 |

队列状态为 `QUEUED`、`RUNNING`、`WAITING_CONFIRMATION`、`SUSPENDED`、`COMPLETED`、`RETURNED`、`CANCELLED`。两个部分唯一索引限制每名维修工至多一项运行任务、每张工单至多一项有效任务。SQLite `BEGIN IMMEDIATE` 将派单、更新、历史与事件一起提交，数据库读取使用一致快照。

预估报价关联 `assessment_id`，住户确认事件保存报价版本、责任版本和应付金额。新增的待派估价均等待住户确认，包括住户应付为零的物业和保修报价。迁移会把仍未取得有效授权的旧估价标记为待确认。

图片复核期间，预估报价状态为 `EVIDENCE_REVIEW`。工单的 `photo_review_id` 与 `photo_review_until` 标识正在处理的上传请求。若进程中断，可在两分钟后重新上传，旧请求无法覆盖新请求。识别完成后清除请求标识；尚需补充损坏经过时，报价继续暂停确认。

## 兼容迁移

1. 关闭服务并备份现有库。生产文件可用 SQLite `.backup` 命令取得一致副本。
2. 用 `python -m web --db /path/to/copied.sqlite3` 启动。初始化会补列、扩展目录并按迁移版本恢复历史任务。
3. 新库初始化 30 户、150 项设备和 6 名维修工。旧库的额外历史资产和运行记录会保留。已开工的历史维修恢复为维修任务，其他有效分配生成诊断任务。同一维修工名下的历史并行任务保留一个运行，其余挂起以备人工协调。
4. 重启后执行 `PRAGMA integrity_check;` 与 `PRAGMA foreign_key_check;` 核对。启动不会重置已有密码、任务、保修记录或确认记录。可关联到工单的历史 Web 对话会导入档案。旧格式缺少逐条时刻时，档案沿用对应工单的创建时间。

## 档案结构

每张工单目录包含 `conversation.json`、`assessments.json`、`quotes.json`、`events.json`、`evidence.json` 和 `evidence/` 下的图片。SQLite 保持权威，文件同步延迟时由读取接口提示。临时文件和原子替换避免 JSON 损坏。启动与后台周期任务会重试未同步项；图片路径由服务器生成。关闭服务后应同时备份 SQLite 与对应档案目录。


## 退单持久化

退单沿用现有表和工单目录。按有效 `queue_item_id` 生成唯一事件编号。退回原因、现场说明及附件相对路径、累计次数、任务前后状态、保留工时、旧报价编号和确认状态都进入 `events.json`。后续复判、重新派单、报价和人工操作继续追加事件。历史报价保留原版本及确认元数据，失效版本标记为 `SUPERSEDED`。

## 人工派单的现场反馈

师傅提交现场反馈、结构化诊断或完工结果后，同一事务结束对应队列任务、记录实耗，写入 `ticket_messages` 和 `events`，并将原 `reviews` 行恢复为 `PENDING`。工单进入 `AWAITING_ADMIN_CONFIRMATION`。复核快照中的 `technician_feedback` 关联反馈原文、人员、消息编号和该师傅在本工单上传的附件。现场完工时间 `completed_at` 与管理员关单时间 `closed_at` 分别保存。管理员确认后工单为 `RESOLVED`，关单原因为 `ADMIN_CONFIRMED`。历史完工记录在管理员主动接收时关联原始完工事件，保留原时间。
