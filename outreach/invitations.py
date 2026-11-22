"""邀约处置：席位释放、替代安排、候补分流与去重。

规则：
- accepted 已占名额；sent 暂保留；declined 立即释放；
- 许可更新使邀请失效的，释放席位但不再向本人重复发出邀请；
- 身份不确定或证据未决的候补只宜先补问，不直接邀约；
- 任何处置都不能扩大居民已经授予的联络许可。
"""
from __future__ import annotations

from dataclasses import dataclass

from .model import EvidenceGraph, Permission, classify
from .planning import (
    Ledger,
    SessionPlan,
    eligible_hosts,
    eligible_residents,
)


@dataclass
class SeatAction:
    session: str
    invitation: str | None
    resident: str | None
    action: str            # release / hold / fill / inquire / block
    reason: str
    channel_limit: tuple[str, ...]


def triage(
    plans: list[SessionPlan],
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
    ledger: Ledger,
) -> dict[str, list[SeatAction]]:
    plan_by_id = {p.session: p for p in plans}
    contacted = {c.resident for c in ledger.commitments}  # 已发过邀请的人
    classification = classify(graph)
    actions: dict[str, list[SeatAction]] = {p.session: [] for p in plans}

    for commitment in ledger.commitments:
        plan = plan_by_id[commitment.session]
        channels = tuple(sorted(permissions[commitment.resident].allowed_channels))
        if commitment.state == "declined":
            actions[plan.session].append(
                SeatAction(
                    plan.session,
                    commitment.invitation,
                    commitment.resident,
                    "release",
                    "居民已明确拒绝，席位释放",
                    channels,
                )
            )
        elif commitment.state == "accepted" and commitment.valid:
            actions[plan.session].append(
                SeatAction(
                    plan.session,
                    commitment.invitation,
                    commitment.resident,
                    "hold",
                    "已答应，固定占座",
                    channels,
                )
            )
        elif commitment.state == "sent" and not commitment.valid:
            actions[plan.session].append(
                SeatAction(
                    plan.session,
                    commitment.invitation,
                    commitment.resident,
                    "release",
                    f"邀请失效：{commitment.note}；释放且不重复打扰本人",
                    channels,
                )
            )
        elif commitment.state == "sent":
            actions[plan.session].append(
                SeatAction(
                    plan.session,
                    commitment.invitation,
                    commitment.resident,
                    "hold",
                    "已发出待回应，席位暂挂保留",
                    channels,
                )
            )

    # 替代安排与候补分流。按场次顺序处理，维护每个时段已被占用/已建议的
    # 居民，保证同一人不会在同一时段被两个场次同时建议（共享约束）。
    used_by_time: dict[str, set[str]] = {"am": set(), "pm": set()}
    inquired: set[str] = set()  # 同一人全局只补问一次，避免重复打扰
    for plan in plans:
        fixed = {c.resident for c in ledger.fixed(plan.session)}
        held = {c.resident for c in ledger.held(plan.session) if c.valid}
        occupied = len(fixed | held)
        free = plan.capacity - occupied
        used_by_time[plan.time_kind] |= fixed | held
        needs_host = plan.requires_host and not any(
            c.role == "host" for c in ledger.fixed(plan.session)
        )

        pool = (
            eligible_residents(plan, graph, permissions)
            - fixed - held - used_by_time[plan.time_kind]
        )
        hosts = (
            eligible_hosts(plan, graph, permissions)
            - fixed - held - used_by_time[plan.time_kind]
        )

        if needs_host:
            ranked_hosts = [
                rid
                for rid in sorted(hosts, key=lambda r: (r in contacted, r))
                if rid not in contacted
            ]
            if ranked_hosts:
                rid = ranked_hosts[0]
                actions[plan.session].append(
                    SeatAction(
                        plan.session,
                        None,
                        rid,
                        "fill",
                        "跟场介绍人席位空缺，可按获准途径发新邀请",
                        tuple(sorted(permissions[rid].allowed_channels)),
                    )
                )
                pool.discard(rid)
                used_by_time[plan.time_kind].add(rid)
            else:
                actions[plan.session].append(
                    SeatAction(
                        plan.session,
                        None,
                        None,
                        "block",
                        "没有符合许可且未被占用的介绍人，该场次不能开桥接安排",
                        (),
                    )
                )

        # 先补问队列：仅身份不确定（本地 token 多候选）的候补先补问；
        # 承办点缺资料造成的"证据不足"不生成补问动作，也不直接邀约。
        # 同一人全局只进入一次补问队列。
        fill_used = sum(1 for a in actions[plan.session] if a.action == "fill")
        free_slot = free - fill_used
        for rid in sorted(pool):
            if free_slot <= 0:
                break
            if classification[rid].ambiguous_candidates and rid not in inquired:
                actions[plan.session].append(
                    SeatAction(
                        plan.session,
                        None,
                        rid,
                        "inquire",
                        "身份记录对应多个候选，先补问确认身份与意愿，确认前不占席",
                        tuple(sorted(permissions[rid].allowed_channels)),
                    )
                )
                inquired.add(rid)
                used_by_time[plan.time_kind].add(rid)
                free_slot -= 1
    return actions


def people_already_contacted(ledger: Ledger) -> set[str]:
    """已收过项目邀约的人，用于避免重复打扰。"""
    return {c.resident for c in ledger.commitments}
