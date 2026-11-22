"""命令行入口：输出联系缺口、规划组合、敏感性与运营台账。

用法：
    python3 -m outreach.cli --data data --as-of 2026-08-25 [--json]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

from inspect_inputs import read_tables

from .invitations import people_already_contacted, triage
from .model import (
    CONNECTED,
    INSUFFICIENT,
    LACKING,
    build_graph,
    group_counts,
    optimistic_classify,
    permission_snapshot,
    pessimistic_classify,
    classify,
    tie_origin_split,
    willing_bridge_blocked,
)
from .planning import (
    build_ledger,
    independent_estimates,
    load_plans,
    plan_portfolio,
    sensitivity,
)
from .views import caseworker_view, host_view, operations_view

DEFAULT_AS_OF = "2026-08-25"


def analyze(directory: Path, as_of: str) -> dict:
    tables = read_tables(directory)
    graph = build_graph(
        tables["residents"],
        tables["sessions"],
        tables["attendance"],
        tables["relationship_reports"],
        as_of,
    )
    permissions = permission_snapshot(
        tables["residents"], tables["permission_updates"], as_of
    )
    plans = load_plans(tables["next_sessions"])
    ledger = build_ledger(tables["invite_history"], plans, graph, permissions)
    base = classify(graph)
    optimistic = optimistic_classify(graph)
    pessimistic = pessimistic_classify(graph)

    definite_portfolio = plan_portfolio(
        plans, graph, permissions, base, ledger,
        target_states=(LACKING,), scenario="definite",
    )
    scenarios = sensitivity(
        plans,
        graph,
        permissions,
        ledger,
        {
            "definite": {"classification": base, "target_states": (LACKING,)},
            "optimistic": {
                "classification": optimistic,
                "target_states": (LACKING,),
            },
            "pessimistic": {
                "classification": pessimistic,
                "target_states": (LACKING, INSUFFICIENT),
            },
        },
    )
    standalone = independent_estimates(
        plans, graph, permissions, base, ledger
    )
    actions = triage(plans, graph, permissions, ledger)
    origins = tie_origin_split(graph)
    blocked = willing_bridge_blocked(graph, permissions)

    return {
        "as_of": as_of,
        "graph": graph,
        "permissions": permissions,
        "plans": plans,
        "ledger": ledger,
        "classification": base,
        "optimistic": optimistic,
        "pessimistic": pessimistic,
        "group_counts": group_counts(graph, base),
        "tie_origins": origins,
        "bridge_blocked": blocked,
        "portfolio": definite_portfolio,
        "sensitivity": scenarios,
        "standalone": standalone,
        "actions": actions,
        "contacted": people_already_contacted(ledger),
    }


def _state_names(state: str) -> str:
    return {
        CONNECTED: "持续有联系",
        LACKING: "明确缺少联结",
        INSUFFICIENT: "证据不足",
    }[state]


def render_text(result: dict) -> str:
    graph: "object" = result["graph"]
    base = result["classification"]
    lines: list[str] = []
    lines.append(f"# 社区互助联系缺口报告（截止 {result['as_of']}）\n")

    # 1. 三态总览与不确定性
    totals = {CONNECTED: 0, LACKING: 0, INSUFFICIENT: 0}
    for rid in graph.residents:
        totals[base[rid].state] += 1
    opt_lacking = sum(1 for s in result["optimistic"].values() if s == LACKING)
    pes_lacking = sum(1 for s in result["pessimistic"].values() if s == LACKING)
    lines.append("## 1. 三态人数与稳健性")
    lines.append(
        f"- 持续有联系 {totals[CONNECTED]}；明确缺少联结 {totals[LACKING]}；"
        f"证据不足 {totals[INSUFFICIENT]}"
    )
    lines.append(
        f"- 缺联人数在不确定记录消解后的区间：{opt_lacking}（乐观）"
        f"～{pes_lacking}（悲观），基准 {totals[LACKING]}"
    )
    flips = sorted(
        rid
        for rid in graph.residents
        if result["optimistic"][rid] != result["pessimistic"][rid]
    )
    lines.append(f"- 结论可能翻转的居民：{', '.join(flips) if flips else '无'}\n")

    # 2. 分组统计
    lines.append("## 2. 按街区 / 时段 / 原小组统计")
    lines.append("| 街区 | 时段 | 原小组 | 有联系 | 缺联结 | 证据不足 |")
    lines.append("| --- | --- | --- | --- | --- | --- |")
    for (ward, avail, group), counts in result["group_counts"].items():
        lines.append(
            f"| {ward} | {avail} | {group} | {counts[CONNECTED]} | "
            f"{counts[LACKING]} | {counts[INSUFFICIENT]} |"
        )
    lines.append("")

    # 3. 联系来源拆分
    origins = result["tie_origins"]
    lines.append("## 3. 原有联系与活动后新联系")
    lines.append(f"- 原有（确认）联系对：{len(origins['pre_existing'])} 对")
    lines.append(
        f"- 活动后由跨日同行新建的持续联系对：{len(origins['new_in_program'])} 对"
    )
    lines.append(
        f"- 确认已撤回、仅余活动内同行证据（不可牵线）："
        f"{len(origins['withdrawn_observed'])} 对"
    )
    for tie in origins["withdrawn_observed"]:
        lines.append(f"  - {tie.a}–{tie.b}，同行日 {', '.join(tie.days)}")
    lines.append("")

    # 4. 牵线受阻
    lines.append("## 4. 图上相邻但无可用牵线人的支持缺口")
    if result["bridge_blocked"]:
        for item in result["bridge_blocked"]:
            lines.append(
                f"- {item['resident']}：{len(item['opportunity_neighbors'])} 位同场"
                f"接触邻居均不可牵线；{item['reason']}"
            )
            for neighbor, reason in list(item["blocked_reasons"].items())[:4]:
                lines.append(f"  - {neighbor}：{reason}")
            if len(item["blocked_reasons"]) > 4:
                lines.append(f"  - 其余 {len(item['blocked_reasons']) - 4} 位同理")
    else:
        lines.append("- 无")
    lines.append("")

    # 5. 独立估算 vs 组合规划
    lines.append("## 5. 备选活动计划（共享约束下的组合）")
    lines.append("### 5.1 各场次独立估算（忽略跨场约束，仅作对照）")
    for session, info in result["standalone"].items():
        shared = info.get("shared_targets", [])
        warn = f"；重复计数：{', '.join(shared)}" if shared else ""
        lines.append(
            f"- {session}（{info['plan']}/{info['time_kind']}）：空闲 "
            f"{info['free_seats']} 席，独立估计可服务 "
            f"{info['standalone_estimate']} 人{warn}"
        )
    lines.append("")
    lines.append("### 5.2 组合优化结果（同时段、席位、介绍人、已答应邀请统一约束）")
    portfolio = result["portfolio"]
    for session in sorted(portfolio.assignments):
        assignment = portfolio.assignments[session]
        served = portfolio.served.get(session, [])
        lines.append(
            f"- {session}：介绍人 {assignment['hosts'] or '—'}；"
            f"参与者 {assignment['guests']}；本席新接触到目标居民 "
            f"{len(served)} 人（{', '.join(served) if served else '—'}）；"
            f"剩余 {portfolio.remaining_capacity[session]} 席"
        )
    lines.append(f"- 组合内可接触到新同伴的缺联居民合计：{portfolio.served_count} 人")
    lines.append(
        f"- 未能安排的目标居民：{', '.join(portfolio.unseated_targets) or '无'}"
    )
    if portfolio.conflicts:
        lines.append(f"- 共享约束冲突：{'; '.join(portfolio.conflicts)}")
    lines.append("")

    # 6. 敏感性
    lines.append("## 6. 不确定记录改变时的稳健性")
    for name, info in result["sensitivity"].items():
        lines.append(
            f"- {name}：目标池 {len(info['target_pool'])} 人，"
            f"可服务 {info['served_count']} 人，"
            f"未安排 {len(info['unseated_targets'])} 人"
        )
    lines.append("")

    # 7. 邀约处置
    lines.append("## 7. 邀约台账与席位处置（避免重复打扰）")
    ledger = result["ledger"]
    for commitment in ledger.commitments:
        flag = "有效" if commitment.valid else "失效"
        lines.append(
            f"- {commitment.invitation} → {commitment.session} "
            f"{commitment.resident}（{commitment.role}/{commitment.state}/{flag}）"
            f"{('：' + commitment.note) if commitment.note else ''}"
        )
    lines.append(f"- 已联系过的居民（不重复打扰）：{', '.join(sorted(result['contacted']))}")
    for session, session_actions in result["actions"].items():
        for action in session_actions:
            lines.append(
                f"  - [{session}] {action.action} "
                f"{action.resident or ''}：{action.reason}"
            )
    lines.append("")
    return "\n".join(lines)


def render_json(result: dict) -> str:
    graph = result["graph"]
    payload = {
        "as_of": result["as_of"],
        "totals": {
            state: sum(1 for c in result["classification"].values() if c.state == state)
            for state in (CONNECTED, LACKING, INSUFFICIENT)
        },
        "lacking_range": {
            "optimistic": sum(1 for s in result["optimistic"].values() if s == LACKING),
            "base": sum(1 for c in result["classification"].values() if c.state == LACKING),
            "pessimistic": sum(1 for s in result["pessimistic"].values() if s == LACKING),
        },
        "residents": {
            rid: {
                "state": item.state,
                "reasons": item.reasons,
                "blind": item.blind,
                "ambiguous_candidates": list(item.ambiguous_candidates),
                "ward": graph.residents[rid]["ward"],
                "availability": graph.residents[rid]["availability"],
                "old_group": graph.residents[rid]["old_group"],
                "allowed_channels": sorted(result["permissions"][rid].allowed_channels),
                "introduce": result["permissions"][rid].introduce,
            }
            for rid, item in result["classification"].items()
        },
        "group_counts": {
            "|".join(key): value for key, value in result["group_counts"].items()
        },
        "tie_origins": {
            key: [
                {
                    "a": tie.a,
                    "b": tie.b,
                    "source": tie.source,
                    "days": list(tie.days),
                    "blocked_from_bridge": tie.blocked_from_bridge,
                }
                for tie in ties
            ]
            for key, ties in result["tie_origins"].items()
        },
        "bridge_blocked": result["bridge_blocked"],
        "portfolio": {
            "assignments": result["portfolio"].assignments,
            "served": result["portfolio"].served,
            "served_count": result["portfolio"].served_count,
            "remaining_capacity": result["portfolio"].remaining_capacity,
            "unseated_targets": result["portfolio"].unseated_targets,
            "conflicts": result["portfolio"].conflicts,
        },
        "sensitivity": result["sensitivity"],
        "standalone_estimates": result["standalone"],
        "seat_actions": {
            session: [action.__dict__ for action in acts]
            for session, acts in result["actions"].items()
        },
        "contacted": sorted(result["contacted"]),
    }
    return json.dumps(payload, ensure_ascii=False, indent=2)


def main() -> None:
    parser = argparse.ArgumentParser(description="社区互助联系缺口与邀约规划")
    parser.add_argument("--data", type=Path, default=Path("data"))
    parser.add_argument("--as-of", default=DEFAULT_AS_OF)
    parser.add_argument("--json", action="store_true", help="输出机器可读 JSON")
    parser.add_argument(
        "--view",
        choices=("report", "caseworker", "host", "operations"),
        default="report",
    )
    parser.add_argument("--ward", help="caseworker 视图的受托街区")
    parser.add_argument("--session", help="host 视图的活动编号")
    args = parser.parse_args()

    result = analyze(args.data, args.as_of)
    if args.view == "report":
        print(render_json(result) if args.json else render_text(result))
    elif args.view == "caseworker":
        if not args.ward:
            parser.error("caseworker 视图需要 --ward")
        view = caseworker_view(
            args.ward, result["graph"], result["permissions"]
        )
        print(json.dumps(view, ensure_ascii=False, indent=2, default=str))
    elif args.view == "host":
        if not args.session:
            parser.error("host 视图需要 --session")
        view = host_view(
            args.session,
            result["plans"],
            result["graph"],
            result["permissions"],
            result["ledger"],
            result["portfolio"],
            result["actions"],
        )
        print(json.dumps(view, ensure_ascii=False, indent=2, default=str))
    else:
        view = operations_view(
            result["graph"],
            result["permissions"],
            result["ledger"],
            result["actions"],
            result["portfolio"],
        )
        print(json.dumps(view, ensure_ascii=False, indent=2, default=str))


if __name__ == "__main__":
    main()
