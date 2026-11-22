"""角色视图：在不扩大联络许可的前提下，按受托范围暴露最小信息。

- 受托社工（caseworker）：只看本街区个案；具体关系仅在本人个案中可见，
  跨街区对象只给出去标识化标签。
- 活动负责人（group_host）：只看自己活动；仅能获知获准 group_host 直接
  联络、且已被安排到该活动的对象；其余只给人数与席位，不给身份。
- 运营人员：看全量邀约台账、失效原因与候补分流，但看到的渠道仅限居民
  已授予的范围，不产生新的联络许可。
"""
from __future__ import annotations

from dataclasses import asdict

from .model import (
    CONNECTED,
    EvidenceGraph,
    Permission,
    Tie,
    classify,
)
from .planning import Ledger, Portfolio, SessionPlan
from .invitations import SeatAction


def _tie_detail(tie: Tie, rid: str, graph: EvidenceGraph, ward: str) -> dict:
    other = tie.b if tie.a == rid else tie.a
    other_row = graph.residents.get(other)
    counterpart = other if other_row and other_row["ward"] == ward else f"{other_row['ward'] if other_row else '?'}街区个案（去标识）"
    return {
        "with": counterpart,
        "source": tie.source,
        "days": list(tie.days),
        "sessions": list(tie.sessions),
        "withdrawn": tie.withdrawn,
        "blocked_from_bridge": tie.blocked_from_bridge,
    }


def caseworker_view(
    ward: str,
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
) -> dict:
    """受托社工的街区个案视图。"""
    classification = classify(graph)
    cases = []
    for rid, row in graph.residents.items():
        if row["ward"] != ward:
            continue
        item = classification[rid]
        ties = [
            _tie_detail(tie, rid, graph, ward)
            for tie in graph.sustained_ties(include_withdrawn_bridge=True)
            if rid in tie.members()
        ]
        opportunities = sorted(
            {
                (tie.b if tie.a == rid else tie.a)
                for tie in graph.pairs("opportunity")
                if rid in tie.members()
            }
        )
        perm = permissions[rid]
        cases.append(
            {
                "resident": rid,
                "availability": row["availability"],
                "old_group": row["old_group"],
                "state": item.state,
                "reasons": item.reasons,
                "sustained_ties": ties,
                "opportunity_contacts_count": len(opportunities),
                "blind_spots": graph.blind_spots.get(rid, []),
                "allowed_channels": sorted(perm.allowed_channels),
                "introduce": perm.introduce,
            }
        )
    summary = {
        "ward": ward,
        "connected": sum(1 for c in cases if c["state"] == CONNECTED),
        "lacking": sum(1 for c in cases if c["state"] == "lacking"),
        "insufficient": sum(1 for c in cases if c["state"] == "insufficient"),
        "cases": cases,
    }
    return summary


def host_view(
    session_id: str,
    plans: list[SessionPlan],
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
    ledger: Ledger,
    portfolio: Portfolio,
    actions: dict[str, list[SeatAction]],
) -> dict:
    """活动负责人只看自己活动的可联系对象与剩余席位。"""
    plan = next(p for p in plans if p.session == session_id)
    assignment = portfolio.assignments.get(session_id, {"hosts": [], "guests": []})
    arranged = set(assignment["hosts"]) | set(assignment["guests"])

    direct_contacts = []
    referral_only = []
    for rid in sorted(arranged):
        perm = permissions[rid]
        entry = {
            "resident": rid,
            "role": "host" if rid in assignment["hosts"] else "guest",
            "allowed_channels": sorted(perm.allowed_channels),
        }
        if "group_host" in perm.allowed_channels:
            direct_contacts.append(entry)
        else:
            # 不暴露身份给活动负责人，只说明需要社工转介
            referral_only.append(
                {"role": entry["role"], "note": "该对象仅允许社工途径，需由受托社工转介"}
            )

    fixed = ledger.fixed(session_id)
    held = [c for c in ledger.held(session_id) if c.valid]
    return {
        "session": session_id,
        "plan": plan.plan,
        "time_kind": plan.time_kind,
        "capacity": plan.capacity,
        "requires_host": plan.requires_host,
        "seats_fixed": len(fixed),
        "seats_held_pending": len(held),
        "remaining_capacity": portfolio.remaining_capacity.get(session_id),
        "direct_contacts": direct_contacts,
        "referral_only_count": len(referral_only),
        "referral_only": referral_only,
        "seat_actions": [asdict(a) for a in actions.get(session_id, [])],
        "note": "仅展示获准 group_host 直接联络且已安排到本活动的对象；其他人不提供身份",
    }


def operations_view(
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
    ledger: Ledger,
    actions: dict[str, list[SeatAction]],
    portfolio: Portfolio,
) -> dict:
    """运营视图：邀约全链路与失效原因，不新增任何联络许可。"""
    return {
        "invitations": [
            {
                "invitation": c.invitation,
                "session": c.session,
                "resident": c.resident,
                "role": c.role,
                "state": c.state,
                "still_valid": c.valid,
                "note": c.note,
                "granted_channels": sorted(
                    permissions[c.resident].allowed_channels
                ),
            }
            for c in ledger.commitments
        ],
        "seat_actions": {
            session: [asdict(a) for a in session_actions]
            for session, session_actions in actions.items()
        },
        "portfolio_served": portfolio.served,
        "portfolio_served_count": portfolio.served_count,
        "remaining_capacity": portfolio.remaining_capacity,
        "conflicts": portfolio.conflicts,
        "rule": "视图只反映居民已授予的渠道；任何后续邀约不得超出该范围",
    }
