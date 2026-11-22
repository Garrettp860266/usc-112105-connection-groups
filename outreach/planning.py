"""下季活动组合规划：共享约束下的可行组合与敏感性估计。

共享约束（必须把整个组合放在一起比较，不能各场次各自算漂亮数字）：
- 同席名额：每场次 capacity 同时容纳参与者与跟场介绍人；
- 同时段冲突：一个人不能承诺两个同一 time_kind 的场次；
- 同一牵线人：介绍人跟场也要占名额，且不能同时段跨场；
- 已答应/暂挂的邀请：accepted 固定占座、sent 暂挂保留、declined 释放；
- 许可：只有现行许可仍有联络途径的人才能被安排，介绍人另需 introduce。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from itertools import combinations

from .model import (
    LACKING,
    INSUFFICIENT,
    Classification,
    EvidenceGraph,
    Permission,
)


@dataclass(frozen=True)
class SessionPlan:
    session: str
    plan: str
    site: str
    time_kind: str
    capacity: int
    requires_host: bool
    allowed_ward: frozenset[str]


@dataclass
class SeatCommitment:
    invitation: str
    session: str
    resident: str
    role: str
    state: str                  # accepted / sent / declined
    valid: bool                 # 与现行许可、时段、街区是否仍相符
    note: str = ""


@dataclass
class Ledger:
    commitments: list[SeatCommitment] = field(default_factory=list)

    def fixed(self, session: str) -> list[SeatCommitment]:
        """已答应并占座的承诺。"""
        return [
            c
            for c in self.commitments
            if c.session == session and c.state == "accepted" and c.valid
        ]

    def held(self, session: str) -> list[SeatCommitment]:
        """已发出待回应、暂挂保留的席位（含应释放的失效邀请标记）。"""
        return [c for c in self.commitments if c.session == session and c.state == "sent"]

    def released(self) -> list[SeatCommitment]:
        return [
            c
            for c in self.commitments
            if c.state == "declined" or not c.valid
        ]


def load_plans(next_sessions: list[dict]) -> list[SessionPlan]:
    return [
        SessionPlan(
            session=row["session"],
            plan=row["plan"],
            site=row["site"],
            time_kind=row["time_kind"],
            capacity=int(row["capacity"]),
            requires_host=bool(row["requires_host"]),
            allowed_ward=frozenset(row["allowed_ward"]),
        )
        for row in next_sessions
    ]


# ---------------------------------------------------------------------
# 邀约台账
# ---------------------------------------------------------------------
def build_ledger(
    invite_history: list[dict],
    plans: list[SessionPlan],
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
) -> Ledger:
    plan_by_id = {p.session: p for p in plans}
    latest: dict[str, dict] = {}
    for row in sorted(invite_history, key=lambda r: r["received_on"]):
        latest[row["invitation"]] = row

    ledger = Ledger()
    for invitation, row in sorted(latest.items()):
        plan = plan_by_id[row["session"]]
        rid = row["resident"]
        resident = graph.residents[rid]
        perm = permissions[rid]
        notes: list[str] = []
        valid = True
        if not perm.reachable:
            valid = False
            notes.append("现行许可已无任何联络途径，席位应释放且不得重复打扰")
        if row["role"] == "host" and not perm.introduce:
            valid = False
            notes.append("现行许可不再允许牵线，不能担任介绍人")
        if resident["availability"] != plan.time_kind:
            valid = False
            notes.append("时段与居民可活动时段不符")
        if resident["ward"] not in plan.allowed_ward:
            valid = False
            notes.append("街区不在活动开放范围")
        ledger.commitments.append(
            SeatCommitment(
                invitation=invitation,
                session=row["session"],
                resident=rid,
                role=row["role"],
                state=row["state"],
                valid=valid,
                note="；".join(notes),
            )
        )

    # 同一人同一时段被多个有效邀请占用——共享约束冲突
    seen: dict[tuple[str, str], str] = {}
    for commitment in ledger.commitments:
        if commitment.state not in ("accepted", "sent") or not commitment.valid:
            continue
        plan = plan_by_id[commitment.session]
        key = (commitment.resident, plan.time_kind)
        if key in seen:
            commitment.note = (
                commitment.note + "；" if commitment.note else ""
            ) + f"与邀请 {seen[key]} 共享同一时段，组合内只能保留一个"
        else:
            seen[key] = commitment.invitation
    return ledger


# ---------------------------------------------------------------------
# 资格与候选池
# ---------------------------------------------------------------------
def eligible_residents(
    plan: SessionPlan,
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
) -> set[str]:
    out = set()
    for rid, row in graph.residents.items():
        perm = permissions[rid]
        if not perm.reachable:
            continue
        if row["availability"] != plan.time_kind:
            continue
        if row["ward"] not in plan.allowed_ward:
            continue
        out.add(rid)
    return out


def eligible_hosts(
    plan: SessionPlan,
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
) -> set[str]:
    return {
        rid
        for rid in eligible_residents(plan, graph, permissions)
        if permissions[rid].introduce
    }


# ---------------------------------------------------------------------
# 组合优化（分支限界，数据规模小，给出可复现的精确最优组合）
# ---------------------------------------------------------------------
@dataclass
class Portfolio:
    assignments: dict[str, dict[str, list[str]]]  # session -> {"hosts": [], "guests": []}
    served: dict[str, list[str]]                  # session -> 接触到新同伴的目标居民
    served_count: int
    target_residents: tuple[str, ...]
    conflicts: list[str]
    unseated_targets: list[str]
    remaining_capacity: dict[str, int]
    scenario: str


def _committed_occupancy(ledger: Ledger, session: str) -> tuple[set[str], set[str], int]:
    """返回 (固定占用者, 暂挂占用者, 已占席位数)。失效的暂挂邀请不计占座。"""
    fixed = {c.resident for c in ledger.fixed(session)}
    held = {c.resident for c in ledger.held(session) if c.valid}
    return fixed, held, len(fixed) + len(held)


def _has_new_companion(
    rid: str, participants: set[str], graph: EvidenceGraph
) -> bool:
    others = participants - {rid}
    if not others:
        return False
    known = graph.sustained_neighbors(rid)
    return any(other not in known for other in others)


def plan_portfolio(
    plans: list[SessionPlan],
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
    classification: dict[str, Classification] | dict[str, str],
    ledger: Ledger,
    target_states: tuple[str, ...] = (LACKING,),
    scenario: str = "definite",
) -> Portfolio:
    def state_of(rid: str) -> str:
        item = classification[rid]
        return item.state if isinstance(item, Classification) else item

    targets = {rid for rid in graph.residents if state_of(rid) in target_states}
    # 愿意且有途径使用该途径的人才能被安排
    targets = {rid for rid in targets if permissions[rid].reachable}

    ordered = sorted(plans, key=lambda p: (p.time_kind, p.session))
    pools: dict[str, set[str]] = {}
    host_pools: dict[str, set[str]] = {}
    base_used: dict[str, set[str]] = {"am": set(), "pm": set()}
    remaining: dict[str, int] = {}
    conflicts: list[str] = []

    for plan in ordered:
        pools[plan.session] = eligible_residents(plan, graph, permissions)
        host_pools[plan.session] = eligible_hosts(plan, graph, permissions)
        fixed, held, occupied = _committed_occupancy(ledger, plan.session)
        for rid in fixed | held:
            if rid in base_used[plan.time_kind]:
                conflicts.append(
                    f"{plan.session}: {rid} 在同一时段已被另一场次占用"
                )
            base_used[plan.time_kind].add(rid)
        remaining[plan.session] = plan.capacity - occupied

    best: dict | None = None
    # 同时段全局已用（含固定/暂挂），按场次递推
    initial_used = {k: set(v) for k, v in base_used.items()}

    def session_score(
        plan: SessionPlan, hosts: set[str], guests: set[str]
    ) -> tuple[int, list[str]]:
        participants = hosts | guests
        served_here = [
            rid
            for rid in sorted(participants)
            if rid in targets and _has_new_companion(rid, participants, graph)
        ]
        return len(served_here), served_here

    def upper_bound(index: int, used: dict[str, set[str]]) -> int:
        reachable = set()
        for plan in ordered[index:]:
            pool = pools[plan.session] - used[plan.time_kind]
            reachable |= pool & targets
        return len(reachable)

    def dfs(index: int, used: dict[str, set[str]], picked: dict, served_so_far: int):
        nonlocal best
        if best is not None and served_so_far + upper_bound(index, used) <= best[0]:
            return
        if index == len(ordered):
            if best is None or served_so_far > best[0]:
                best = (served_so_far, {k: (set(v[0]), set(v[1])) for k, v in picked.items()})
            return

        plan = ordered[index]
        fixed, held, _ = _committed_occupancy(ledger, plan.session)
        pool = pools[plan.session] - used[plan.time_kind]
        hosts_pool = host_pools[plan.session] - used[plan.time_kind]
        cap = max(remaining[plan.session], 0)

        host_choices: list[frozenset[str]] = [frozenset()]
        if plan.requires_host:
            # 固定承诺里已有有效 host 则无需再选
            if any(c.role == "host" for c in ledger.fixed(plan.session)):
                host_choices = [frozenset()]
            else:
                host_choices = [frozenset({h}) for h in sorted(hosts_pool)]
                if not host_choices:
                    # 无介绍人：该场次无法满足跟场要求，整体跳过
                    picked[plan.session] = (set(), set())
                    dfs(index + 1, used, picked, served_so_far)
                    del picked[plan.session]
                    return

        for hosts in host_choices:
            slots = cap - len(hosts)
            if slots < 0:
                continue
            guest_pool = pool - set(hosts)
            # 剪枝：目标居民的取法全枚举；非目标居民最多取 1 个——更多的
            # 非目标既不会增加被服务目标人数，也不会改变"是否有新同伴"判定。
            target_guests = sorted(r for r in guest_pool if r in targets)
            other_guests = sorted(r for r in guest_pool if r not in targets)
            max_targets = min(slots, len(target_guests))
            for target_take in range(max_targets, -1, -1):
                for chosen_targets in combinations(target_guests, target_take):
                    target_set = set(chosen_targets)
                    filler_options: list[frozenset[str]] = [frozenset()]
                    if target_take < slots and other_guests:
                        filler_options = [
                            frozenset(),
                            frozenset({other_guests[0]}),
                        ]
                    for filler in filler_options:
                        guest_set = target_set | set(filler)
                        if len(guest_set) > slots:
                            continue
                        hosts_set = set(hosts)
                        all_new = hosts_set | guest_set
                        participants = all_new | fixed | held
                        score, _ = session_score(plan, hosts_set, participants)
                        picked[plan.session] = (hosts_set, guest_set)
                        used[plan.time_kind] |= all_new
                        dfs(index + 1, used, picked, served_so_far + score)
                        used[plan.time_kind] -= all_new
                        del picked[plan.session]

    dfs(0, initial_used, {}, 0)

    assignments: dict[str, dict[str, list[str]]] = {}
    served: dict[str, list[str]] = {}
    used_final = {k: set(v) for k, v in base_used.items()}
    if best is not None:
        for plan in ordered:
            hosts, guests = best[1].get(plan.session, (set(), set()))
            fixed, held, _ = _committed_occupancy(ledger, plan.session)
            full_hosts = hosts | {c.resident for c in ledger.fixed(plan.session) if c.role == "host"}
            full_guests = guests | {
                c.resident
                for c in ledger.fixed(plan.session)
                if c.role == "guest"
            }
            assignments[plan.session] = {
                "hosts": sorted(full_hosts),
                "guests": sorted(full_guests),
            }
            participants = full_hosts | full_guests | held
            _, served_here = session_score(plan, full_hosts, participants)
            served[plan.session] = served_here
            used_final[plan.time_kind] |= hosts | guests

    seated = {rid for ids in served.values() for rid in ids}
    unseated = sorted(targets - {r for v in assignments.values() for r in v["hosts"] + v["guests"]})
    remaining_capacity = {}
    for plan in ordered:
        fixed, held, occupied = _committed_occupancy(ledger, plan.session)
        chosen = best[1].get(plan.session, (set(), set())) if best else (set(), set())
        remaining_capacity[plan.session] = plan.capacity - occupied - len(chosen[0]) - len(chosen[1])

    return Portfolio(
        assignments=assignments,
        served=served,
        served_count=len(seated),
        target_residents=tuple(sorted(targets)),
        conflicts=conflicts,
        unseated_targets=unseated,
        remaining_capacity=remaining_capacity,
        scenario=scenario,
    )


def independent_estimates(
    plans: list[SessionPlan],
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
    classification: dict[str, Classification] | dict[str, str],
    ledger: Ledger,
    target_states: tuple[str, str] = (LACKING, INSUFFICIENT),
) -> dict[str, dict]:
    """各场次单独估算（忽略跨场共享约束），用于暴露"漂亮预计"的重复占用。"""
    def state_of(rid):
        item = classification[rid]
        return item.state if isinstance(item, Classification) else item

    estimates = {}
    for plan in plans:
        pool = eligible_residents(plan, graph, permissions)
        hosts_pool = eligible_hosts(plan, graph, permissions)
        fixed, held, occupied = _committed_occupancy(ledger, plan.session)
        target_pool = {
            rid for rid in pool if state_of(rid) in target_states
        }
        host_available = bool(hosts_pool) or any(
            c.role == "host" for c in ledger.fixed(plan.session)
        )
        free_seats = max(plan.capacity - occupied, 0)
        estimates[plan.session] = {
            "plan": plan.plan,
            "time_kind": plan.time_kind,
            "free_seats": free_seats,
            "target_candidates": sorted(target_pool),
            "host_available": host_available,
            "standalone_estimate": (
                min(len(target_pool), free_seats) if host_available or not plan.requires_host else 0
            ),
        }

    # 标出独立估算里被多个场次重复计数的人
    usage: dict[str, list[str]] = {}
    for session, info in estimates.items():
        for rid in info["target_candidates"]:
            usage.setdefault(rid, []).append(session)
    for rid, sessions in usage.items():
        if len(sessions) > 1:
            for session in sessions:
                estimates[session].setdefault("shared_targets", []).append(rid)
    return estimates


def sensitivity(
    plans: list[SessionPlan],
    graph: EvidenceGraph,
    permissions: dict[str, Permission],
    ledger: Ledger,
    scenarios: dict[str, dict],
) -> dict[str, dict]:
    """在不同分类情景下重跑同一组合优化，观察结论稳健性。

    scenarios: 名称 -> {"classification": ..., "target_states": ...}
    """
    out = {}
    for name, spec in scenarios.items():
        portfolio = plan_portfolio(
            plans,
            graph,
            permissions,
            spec["classification"],
            ledger,
            target_states=spec["target_states"],
            scenario=name,
        )
        out[name] = {
            "served_count": portfolio.served_count,
            "target_pool": list(portfolio.target_residents),
            "assignments": portfolio.assignments,
            "served_by_session": portfolio.served,
            "remaining_capacity": portfolio.remaining_capacity,
            "unseated_targets": portfolio.unseated_targets,
            "conflicts": portfolio.conflicts,
        }
    return out
