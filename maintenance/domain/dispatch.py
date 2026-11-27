from maintenance.domain.rule_config import read_rule

DISPATCH = read_rule("dispatch")
if min(DISPATCH["response_scale_minutes"], DISPATCH["workload_scale"]) <= 0:
    raise ValueError("派单评分的时间与负载基准必须大于零")


def rank_candidates(candidates: list[dict]) -> list[dict]:
    ranked = []
    for person in candidates:
        response_score = 1 - min(person["eta"] / DISPATCH["response_scale_minutes"], 1)
        workload_score = 1 - min(person["workload"] / DISPATCH["workload_scale"], 1)
        score = round(DISPATCH["response_weight"] * response_score + DISPATCH["workload_weight"] * workload_score, 6)
        ranked.append({**person, "score": score})
    return sorted(ranked, key=lambda p: (-p["score"], p["eta"], p["workload"], p["id"]))
