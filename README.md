# SLAI 长租公寓智能报修与派单

这是选拔营第二题的可运行原型，采用单智能体、JSON 规则配置、确定性派单和 SQLite。房屋、维修人员、预计到场时间以及升级记录均为演示数据。业务规则和数据可以按正式任务书替换。

设计来源：[选拔营实训专项方案](https://app.notion.com/p/423f09c89cd281cb8031eb471eed6f9a)。

## 启动与切换

### 住户、员工独立登录

无需安装前端依赖，在仓库根目录启动：

```bash
python3 -m web --init-demo-accounts
```

两个登录网址不同，登录后从账号读取角色，不再通过界面切换身份：

| 登录入口 | 登录后界面与权限 |
| --- | --- |
| [住户登录](http://127.0.0.1:8000/resident/login) | `/resident/app`：与报修助手交互，只查看与结束账号绑定房号的工单，查看维修人员、预计到场时间与维修记录 |
| [员工登录](http://127.0.0.1:8000/staff/login) · 维修工 | `/staff/technician`：只查看分配给本人的任务，接单、开工、填写维修记录和实际完工时间、挂起、恢复、填写原因退单 |
| [员工登录](http://127.0.0.1:8000/staff/login) · 管理员 | `/staff/admin`：处理升级事项（派单或关单），查看全部工单、指标、趋势和操作记录，筛选与导出 CSV |

初始化会创建 `admin`、`resident302`、`resident401`、`techa` 至 `teche` 等演示账号。**每个账号使用独立随机密码**，启动终端会显示账号文件路径，文件位于数据库旁，如 `data/maintenance.accounts-xxxxxx.txt`，仅本机当前用户可读写（权限 `0600`），已加入 Git 忽略。再次使用 `--init-demo-accounts` 只创建缺失账号，不会重置已有密码。后续启动可以省略该参数。

默认 `--provider demo` 使用明确标注的离线规则演示，不调用模型。选择真实智能体时，复用原有服务商与密钥配置：

```bash
python3 -m web --provider openai
python3 -m web --provider deepseek
python3 -m web --port 8080 --db /tmp/slai-demo.sqlite3 --init-demo-accounts
```

演示流程：在住户入口用 `resident302` 登录 → 点击「空调不制冷」→ 选择本房设备 → 确认派单 → 在另一个标签页打开员工入口，用获派维修人员账号（通常为 `techa`）登录 → 接单 → 开工 → 填写维修记录 → 完成维修。随后用员工账号 `admin` 登录后台查看记录。员工端与住户端使用不同名称、不同路径的 Cookie，可以在同一浏览器同时登录；同一入口更换账号会撤销该浏览器原会话。`resident401` 可演示无人可派。

三端共享 SQLite 数据，页面每 10 秒同步。工单可见范围按账号绑定房号或维修工划分，对话按账号归属隔离。已有数据库自动迁移并保留工单；旧版匿名对话没有可验证的账号归属，保留在数据库中，但不会自动绑定给新账号。工单状态与维修记录仍兼容原有 CLI。退单、结束报修、维修记录修改和完工操作均保留事件记录及操作账号 ID。

登录包含 PBKDF2 密码哈希、服务端会话、12 小时过期、退出撤销、`HttpOnly` / `SameSite=Strict` Cookie、写操作 CSRF 校验及登录失败限流。角色和数据范围均由服务端检查，改网址、改请求中的房号或维修工 ID 不能切换权限。

服务目前只监听 `127.0.0.1`，允许的 Host 为带当前端口的 `localhost` 或 `127.0.0.1`。这是本地原型；对外部署需要配置正式域名的 Host/Origin 校验、HTTPS（可启用 `--secure-cookies`）和正式账号开通、停用与找回流程，不能直接暴露为生产服务。预计到场时间仍是演示数据；危险信号进入管理员工作台的紧急复核队列，提醒住户在安全地点联系物业或当地应急服务。使用真实服务商时，报修对话会发给所选模型服务商，密钥只在 Python 服务端读取。

### 原有命令行入口

在仓库根目录运行。需要 Python 3.10 或更高版本，使用标准库。

```bash
python3 -m cli.app --trace
```

默认使用 OpenAI。启动时选择 DeepSeek：

```bash
python3 -m cli.app --provider deepseek --trace
```

对话中输入 `/provider deepseek` 或 `/provider openai` 即可切换，现有报修会话继续使用。输入 `/new` 开始新会话，`/exit` 退出。切换后，下一次模型请求会将当前会话的报修文本发给所选服务商。

| 服务商 | 默认模型 | 密钥环境变量 | 本地备用文件 |
| --- | --- | --- | --- |
| OpenAI | `gpt-5.4-nano` | `OPENAI_API_KEY` | `APIs/OPENAI API key.txt` |
| DeepSeek | `deepseek-flash` | `DEEPSEEK_API_KEY` | `APIs/deepseek API key.txt` |

项目优先读取环境变量，其次读取已有的本地密钥文件。Git 已忽略这两个文件。可用 `SLAI_PROVIDER` 设置默认服务商，或用 `OPENAI_MODEL` 和 `DEEPSEEK_MODEL` 覆盖默认模型。覆盖模型需支持对应接口的函数工具调用。

## 演示操作

1. 输入「空调从昨晚开始不制冷」。
2. 补充「302房，没有异响和焦味」。
3. 输入「确认派单」。工具日志会显示合格候选、排序、工单编号及待接单状态。
4. 新建会话后，可用「401房空调不制冷」再确认派单，演示无人可派。输入「闻到燃气味」可演示危险信号优先和管理员复核。

工单默认保存到 `data/maintenance.sqlite3`。可用 `--db /path/to/demo.sqlite3` 指定独立数据库。将下面的 `T-xxx` 替换为派单回复中的实际编号：

```bash
python3 -m cli.app --ticket T-xxx
python3 -m cli.app --provider deepseek --reject T-xxx --return-reason misclassified --return-note "现场确认是水龙头进水管漏水"
python3 -m cli.app --accept T-xxx
python3 -m cli.app --start T-xxx
python3 -m cli.app --resolve T-xxx
```

`--reject` 会记录拒单并尝试改派。CLI 是面向可信本机操作人员的管理/演示工具，不使用网页登录会话。通知接口仍为本地模拟。

## 代码入口

| 模块 | 用途 |
| --- | --- |
| `maintenance_agent/` | 智能体对话、工具、提示词、模型接入和离线提取器 |
| `maintenance/` | 领域模型、认证和工单服务，模块契约位于 `ports.py` |
| `rules/` | 安全信号、故障排查和派单评分的 JSON 配置 |
| `catalog/` | 公寓、员工、设备和按设备类型划分的故障，字段见[数据字典](catalog/schemas/README.md) |
| `storage/` | 目录读取、SQLite 适配器、账号初始化和密码处理 |
| `web/` | HTTP 路由及网页，三端界面位于 `static/js/` |
| `cli/`、`tests/` | 命令行、离线验证及自动化测试 |

原启动命令 `python3 -m maintenance_agent.web`、`python3 -m maintenance_agent.app` 和 `python3 -m maintenance_agent.evaluate` 仍可使用。

接口定义和请求说明见 [模块结构与接口](docs/architecture.md)。

派单在同一个 SQLite 写事务中检查重复工单和人员容量，然后保存工单及分配记录。评分使用 70% 响应时间和 30% 工作负载，采用专项方案的演示权重。危险信号由原文规则和结构化提取共同检查，升级时保存住户原话、紧急标记和复核编号。

## 验证

```bash
python3 -m cli.app --check-api all
python3 -m cli.evaluate
python3 -m unittest discover -s tests -p 'test_*.py'
```

API 检查使用两家真实接口提取同一条虚构报修。离线用例使用模拟提取结果验证流程和 SQLite 状态。

## 房间设备台账

设备目录位于 [catalog/equipment](catalog/equipment/)。每张 CSV 的首列都是该表的唯一主键。启动服务时按 ID 导入 SQLite，房间查询使用 `unit_id` 索引。随仓提供 302 和 401 房的演示资产。

| 文件 | 一行代表 | 字段 |
| --- | --- | --- |
| `device_types.csv` | 一类设备 | `device_type_id` 类型编号，`display_name` 类型名称 |
| `device_models.csv` | 一个型号 | `model_id` 型号编号，`device_type_id` 所属类型，`model_name` 型号名称 |
| `unit_devices.csv` | 一台实物 | `device_id` 资产编号，`unit_id` 房间编号，`model_id` 型号编号，`location` 房内位置，`installed_on` 安装日期，`removed_on` 拆除日期 |

同一房间可以有多行相同型号。新增设备分配新资产编号，拆除时保留原行并填写实际拆除日期。日期格式为 `YYYY-MM-DD`，未知安装日期可留空，拆除日期留空表示在用。直接从 CSV 删行不会注销数据库中的设备。

住户登录后可以在「本房设备」查看台账。确认派单时按位置、型号和编号选择故障设备，清单外的设备报修后进入人工复核。CLI 支持 `确认派单 EQ-002` 或 `确认派单 未登记`。工单使用 `device_id` 关联资产，同房同型号的不同实物可分别追踪。旧工单的资产编号保留为空。

## 人工复核、插队与挂起

紧急、目录外或无法理解的问题自动进入后台「待人工复核」。已知设备缺一项信息时助手可先追问一次。管理员核实情况后选择房间（如缺失）、维修专业并填写处理说明，可选择派单或关单；住户在「人工复核」查看结果。

紧急单优先使用有余量的合格维修工。满负荷时可挂起该维修工的一张普通单以释放名额，优先选择尚未接单的任务。没有合格人手或可挂起任务时，保留在待复核队列。维修工也可填写原因主动挂起。恢复时回到挂起前的状态，保留原负责人、开工时间和维修记录，并重新核对容量和占用名额的紧急单。

运行 `python3 -m web --provider deepseek` 启动真实模型。运行 `python3 -m cli.check_deepseek` 可使用虚构描述和临时数据库复测五个场景：口语确认派单、目录外设备、人员被困、无法描述故障、维修工纠正故障类型。


### 住户原话与退单复判

维修工在工单详情查看住户原话，管理员在复核事项中查看原话和历次退单反馈。首次退回自动派发的工单时，选择「故障识别错误」「超出维修能力」或「其他原因」，可补充现场观察。助手结合原分类、住户原话和此次反馈重新判断，按修正后的专业改派，或将有风险、分类仍不清楚、缺少合适人员的事项交由管理员。

同一工单累计第二次退回时直接转人工，沿用原工单号。管理员可指定符合专业和区域要求的维修工。人工派发的工单可正常接单、挂起和完工，退回入口关闭。旧工单从可关联的报修会话回填原话，缺少原文的工单显示「历史报修记录」。
