# 存量数据字典

文件使用 UTF-8 CSV，首列为本表主键。所有编号按文本读取，前导零属于编号的一部分。以下路径相对于 `catalog/`。管理员账号和住户账号的凭据由认证服务保存。

| 表 | 主键 | 其他字段 |
| --- | --- | --- |
| `housing/units.csv` | `unit_id` | `region` 服务区域 |
| `people/employees.csv` | `employee_id` | `name` 姓名，`role` 岗位（admin 或 technician），维修工另填以下派单字段 |
| `equipment/device_types.csv` | `device_type_id` | `display_name` 类型名称 |
| `equipment/device_models.csv` | `model_id` | `device_type_id` 引用设备类型，`model_name` 型号名称 |
| `equipment/unit_devices.csv` | `device_id` | `unit_id` 引用房间，`model_id` 引用型号，`location` 房内位置，`installed_on` 安装日期和 `removed_on` 拆除日期均可空 |
| `faults/by_device_type/<device_type_id>.csv` | `fault_type_id` | 文件名对应设备类型；`symptom` 为工单和模型使用的症状代码，`display_name` 是该代码的中文名称 |

每台实物占一行。日期采用 YYYY-MM-DD，在用设备的拆除日期留空。不同设备类型可共享症状代码，同一代码的中文名称须一致，故障编号跨文件唯一。

维修工的 `skill` 引用设备类型，`region` 指定服务区域。首次导入使用 `qualified`（有资质）和 `available`（可派单），取值为 0 或 1。`eta_minutes`（预计到场分钟数）、`base_load`（初始负载）、`capacity`（工单容量）均为非负整数。管理员的这些字段留空。重启时刷新目录中的名称、技能和区域，既有人员的运行时派单参数继续沿用。
