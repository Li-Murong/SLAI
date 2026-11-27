"""Read the shared CSV reference data, independently of the runtime database."""
import csv

from maintenance.config import CATALOG


def rows(table, fields):
    path = CATALOG / f"{table}.csv"
    with path.open(encoding="utf-8-sig", newline="") as source:
        reader = csv.DictReader(source)
        if reader.fieldnames != fields:
            raise ValueError(f"{path.name} 表头应为 {','.join(fields)}")
        seen = set()
        for row in reader:
            if None in row or None in row.values():
                raise ValueError(f"{path.name} 第 {reader.line_num} 行列数有误")
            values = [row[field].strip() for field in fields]
            if not values[0] or values[0] in seen:
                raise ValueError(f"{path.name} 第 {reader.line_num} 行主键缺失或重复")
            seen.add(values[0])
            yield values


def load_faults(types):
    faults = {}
    symptoms = {}
    for device_type in types:
        source = f"faults/by_device_type/{device_type}"
        for fault_id, symptom, label in rows(source, ["fault_type_id", "symptom", "display_name"]):
            if not symptom or not label or fault_id in faults or symptoms.setdefault(symptom, label) != label:
                raise ValueError(f"{source}.csv 故障编号或名称无效：{fault_id}")
            faults[fault_id] = (device_type, symptom)
    if len(set(faults.values())) != len(faults):
        raise ValueError("同类设备的故障代码重复")
    return faults, symptoms


DEVICE_TYPES = dict(rows("equipment/device_types", ["device_type_id", "display_name"]))
FAULT_TYPES, SYMPTOMS = load_faults(DEVICE_TYPES)


def employees():
    fields = ["employee_id", "name", "role", "skill", "region", "qualified", "available",
              "eta_minutes", "base_load", "capacity"]
    for values in rows("people/employees", fields):
        employee = dict(zip(fields, values))
        if not employee["name"] or employee["role"] not in {"admin", "technician"}:
            raise ValueError(f"员工姓名或岗位无效：{values[0]}")
        if employee["role"] == "technician":
            if employee["skill"] not in DEVICE_TYPES or not employee["region"]:
                raise ValueError(f"维修员技能或区域无效：{values[0]}")
            for field in fields[5:]:
                employee[field] = int(employee[field])
                if employee[field] < 0 or (field in {"qualified", "available"} and employee[field] > 1):
                    raise ValueError(f"维修员字段 {field} 无效：{values[0]}")
        yield employee
