# SLAI V2 · 长租公寓智能报修

SLAI 是运行在本地的 Python + SQLite 报修演示系统。住户提交文字和图片，维修工诊断和维修，管理员协调安全、责任、报价、群体事件及维修资源。房源、设备、费用、工时和保修均为**模拟数据**。时间随任务队列变化，是估算值。费用确认是业务记录，系统无支付或结算接口。

## 启动演示

需要 Python 3.10 或更高版本。运行依赖为 Pillow，其余 Web、数据库及模型请求由 Python 标准库提供。

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python -m web --db data/demo.sqlite3 --init-demo-accounts --port 8000
```

- [住户入口](http://127.0.0.1:8000/resident/login)，可用 `resident102` 报修并查看工单及报价。用其他房号账号可测试工单隔离。
- [维修工入口](http://127.0.0.1:8000/technician/login)，使用工单分配的维修工账号（`techa`–`techf`）接单、诊断和维修。
- [管理员入口](http://127.0.0.1:8000/admin/login)，使用 `admin` 测试人工处理中心、排队和审计。三种角色可在同一浏览器的不同标签页同时登录。
- 初始化生成随机密码，凭据文件路径 `data/demo.accounts-*.txt` 打印至终端，文件权限为 `0600`。重复初始化只补缺失账号。
- 要重新演示，可在关闭服务器后运行 `python -m cli.init_demo --db data/demo.sqlite3 --reset-demo`，清理该演示库、凭据和档案并重建模拟数据。建议用独立演示库。

## 业务操作

1. 住户提交报修后立即生成工单。信息充分时给出安全自处理建议或进入责任与报价流程。信息不充分时，按设备、可观察现象和影响范围逐项追问，每轮只问一个，最多五轮。第五问得到回复后，信息足够就继续，仍缺信息则在原工单转人工。进度查询和单独询价不会消耗问询轮次。危险信号立即提示安全处置并进入人工处理。
2. 自处理恢复可确认完成。自处理失败沿用工单。72 小时未反馈时自动归档，档案保留「修复结果待确认」。
3. 预估报价由目录计算，并在对话中展示明细。适合先自查的故障也会显示目录参考价，可选择「查看预估报价」核对承担方及应付金额。住户承担时需显式确认该版本及授权诊断。物业或保修承担时，住户确认维修安排即可进入队列。
4. 维修工接单后先诊断，提交现场故障、说明、方案、配件、实际费用和模拟工时。住户承担实际费用时，确认后才能开始正式维修。更新收费方案会使旧确认失效。
5. 维修工端的「我的工单」区分当前执行、待执行、等待确认或协调、挂起和已完成。队列按执行顺序展示房号、任务阶段和模拟工时。维修工可安全暂停任务、更新剩余工时及恢复排队。系统按足够资质和最早可开始时间派单。等待报价确认不占执行时间。紧急任务优先入队，正在执行的任务由管理员确认安全后人工暂停。
6. 管理员在人工处理中心查看工单证据、沟通、更正故障、调整责任、处理争议或安排诊断。人工复核中的模拟维修费用参考表可按专业查看，选择「填入费用」后可修改三项明细，再选择「处理责任与报价」。人工接管后普通自动流程暂停，管理员核实后可交回。人工诊断默认免费，配置诊断费时必须先取得独立确认，后续维修单独报价。
7. 三户在十分钟内报告同类整屋停电或停水时创建疑似群体事件，管理员可确认、排除、安排统一检修或记录恢复。

## 退回工单

维修工可退回仍分配给本人的任务。请选择原因并填写具体说明，可随退单附现场照片。首次自动派单退回会结合原工单证据复判。累计第二次或退回人工派单时，由管理员接手。改派会排除该工单历次退回人员。

退单会立即释放原队列任务并保存已投入工时。原工单持续显示复判、人工处理或新派单进度。故障、责任、方案或费用变化时，住户按新版本确认相应报价。仅更换维修人员时，可沿用有效报价及已核实维修方案。CLI 退单需要同时传入 `--return-reason` 和 `--return-note`。

## 文本及视觉模型

网页和交互式 CLI 默认使用 **DeepSeek** 处理文字，包括报修对话和退单复判。密钥读取顺序为 `DEEPSEEK_API_KEY`、`APIs/deepseek API key.txt`，可用 `DEEPSEEK_MODEL` 覆盖模型。网页保留 `--provider demo` 的离线文字模式和 `--provider openai` 的切换入口。

网页默认使用 **OpenAI** 识别图片，模型为 `gpt-4.1-mini`。密钥读取顺序为 `SLAI_VISION_API_KEY`、`OPENAI_API_KEY`、`APIs/OPENAI API key.txt`。选择照片后，可勾选 OpenAI 视觉识别授权，再点击「发送图片」。识别成功后，图片描述会显示在对话中，DeepSeek 将结合描述和住户的文字继续判断。缺少 OpenAI 密钥、未授权或识别失败时，系统会保留本地原图。可用 `SLAI_VISION_MODEL` 和 `SLAI_VISION_TIMEOUT` 调整模型与超时。设置自定义 `SLAI_VISION_ENDPOINT` 时须提供专用的 `SLAI_VISION_API_KEY`。在 `--provider demo` 模式下，可通过显式提供专用视觉密钥开启外部图片识别。 [OpenAI 图片输入文档](https://developers.openai.com/api/docs/guides/images-vision)

```sh
python -m cli.app --check-api deepseek
python -m cli.app --check-vision /path/to/synthetic.png
python -m cli.app --db data/demo.sqlite3 --trace
```

CLI 仍支持 `--ticket`、`--accept`、`--start`、`--resolve --note`、`--reject --return-reason`。上门诊断用 `--diagnose ID --diagnosis-json FILE`，诊断 JSON 使用与网页操作相同的 `fault_type`、`cause`、`plan`、`note`、`minutes`、`line_items` 字段。演示的付费确认请通过住户门户执行。

## 数据及验证

- 默认运行库为 `data/maintenance.sqlite3`，档案在 `data/tickets/`。独立库使用同目录内的 `<库名>.tickets/`。原图通过受权限控制的接口访问。
- 旧库首次打开自动兼容迁移。先复制数据库做备份，详见[数据库说明](docs/database.md)。
- 执行 `python -m unittest discover -s tests -v` 和 `python -m cli.evaluate`。HTTP 集成测试需要绑定本机临时回环端口。
- [架构与状态机](docs/architecture.md) · [测试与开发报告](docs/test-report.md) · [五分钟演示](docs/demo.md)
