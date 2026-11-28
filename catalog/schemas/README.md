# SLAI 演示参考数据

CSV 使用 UTF-8、稳定编号和固定表头。房号覆盖 101–605 每层 5 户，共六层，全部属 A 栋同一区域。

- `housing/units.csv` 存储房号与服务区域。
- `equipment/device_types.csv`、`device_models.csv`、`unit_devices.csv` 存储类别、型号、模拟参考购置成本、资产位置及日期。
- `equipment/warranties.csv` 存储模拟保修起止、覆盖范围和排除条件。缺少保修行代表保修信息缺失。
- `people/employees.csv` 存储账号种子和基本人员信息。`technician_skills.csv` 可为同一人配置多个专业、对应资质及保修服务资格。
- `faults/by_device_type/` 存储故障类型；排查及责任规则保存在 `rules/`。
- `pricing/repair_prices.csv` 存储模拟上门费、人工费和配件费（整数分）、诊断及维修分钟、建议配件及生效期。未知故障只有模拟诊断时长。

初始化脚本及迁移方式见 [README](../../README.md) 和 [数据库说明](../../docs/database.md)。
