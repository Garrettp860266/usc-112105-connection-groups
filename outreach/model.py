"""证据建模：许可快照、联系证据图、居民三态分类与不确定性。

事实分级（资料约定允许记录两种不同事实，不能互相冒充）：
- confirmed：本人确认的持续关系；撤回记录从 effective 日起使原确认失效。
- observed ：关系未获确认时，跨至少两个不同自然日、双方均可识别的明确
             同行（walk_pair 同组），属于活动内持续联系证据。
- opportunity：同场（co_attendance，含可识别的同场）仅算接触机会。

身份不确定的本地 token（多个候选居民）只能保留候选范围，不能算到某个
具体居民头上；承办点未覆盖全场（complete=false）的场次只形成盲区，
不能据此推断某人没有别的联系。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, timedelta
from itertools import combinations
from typing import Iterable

OBSERVATION_WINDOW_DAYS = 28

# 三态
CONNECTED = "connected"          # 持续有联系
LACKING = "lacking"              # 明确缺少联结
INSUFFICIENT = "insufficient"    # 证据不足

# 联系来源
SRC_CONFIRMED = "confirmed"
SRC_OBSERVED = "observed"
SRC_OPPORTUNITY = "opportunity"


def _d(value: str) -> date:
    return date.fromisoformat(value)


@dataclass(frozen=True)
class Permission:
    """某位居民在截止日的现行联络许可。"""

    resident: str
    allowed_channels: frozenset[str]
    introduce: bool
    as_of: str
    source_revision: str | None

    @property
    def reachable(self) -> bool:
        """没有任何获准途径的人不能被列入邀约名单。"""
        return bool(self.allowed_channels)


@dataclass(frozen=True)
class Tie:
    a: str
    b: str
    source: str                      # confirmed / observed / opportunity
    days: tuple[str, ...]            # 涉及的自然日（机会与观察证据用）
    sessions: tuple[str, ...]
    withdrawn: bool = False          # 确认关系已被撤回
    blocked_from_bridge: bool = False  # 撤回关系不得再作为可介绍桥梁

    def members(self) -> tuple[str, str]:
        return tuple(sorted((self.a, self.b)))


@dataclass
class EvidenceGraph:
    residents: dict[str, dict]
    # 成员对 -> 证据列表（同一对可能同时有确认、观察、机会证据）
    ties: dict[tuple[str, str], list[Tie]] = field(default_factory=dict)
    ambiguous_tokens: dict[str, list[dict]] = field(default_factory=dict)
    # 居民 -> 受影响的盲区记录（不完整场次或身份不确定）
    blind_spots: dict[str, list[dict]] = field(default_factory=dict)
    sessions: dict[str, dict] = field(default_factory=dict)
    as_of: str = ""

    # ---- 基础查询 -------------------------------------------------
    def pairs(self, source: str | None = None) -> list[Tie]:
        out: list[Tie] = []
        for edges in self.ties.values():
            for tie in edges:
                if source is None or tie.source == source:
                    out.append(tie)
        return out

    def sustained_ties(self, include_withdrawn_bridge: bool = False) -> list[Tie]:
        """持续联系边（确认或活动内同行证据）。

        include_withdrawn_bridge=True 时仍返回撤回对的观察证据边，
        但其 blocked_from_bridge 已标明不可牵线；撤回的确认边本身一律
        不作为持续联系的确认来源。
        """
        out = []
        for tie in self.pairs():
            if tie.source not in (SRC_CONFIRMED, SRC_OBSERVED):
                continue
            if tie.blocked_from_bridge and not include_withdrawn_bridge:
                continue
            if (
                tie.blocked_from_bridge
                and tie.source == SRC_CONFIRMED
            ):
                continue
            out.append(tie)
        return out

    def opportunity_neighbors(self, resident: str) -> set[str]:
        return {
            other
            for tie in self.pairs(SRC_OPPORTUNITY)
            for other in tie.members()
            if resident in tie.members() and other != resident
        }

    def sustained_neighbors(self, resident: str) -> set[str]:
        out: set[str] = set()
        for tie in self.sustained_ties(include_withdrawn_bridge=True):
            if resident in tie.members():
                for other in tie.members():
                    if other != resident:
                        out.add(other)
        return out

    def bridgeable_neighbors(self, resident: str) -> set[str]:
        """可经本人牵线的对象：未撤回的持续联系边。"""
        out: set[str] = set()
        for tie in self.sustained_ties(include_withdrawn_bridge=False):
            if resident in tie.members():
                for other in tie.members():
                    if other != resident:
                        out.add(other)
        return out

    def connected_residents(self) -> set[str]:
        out: set[str] = set()
        for tie in self.sustained_ties(include_withdrawn_bridge=True):
            out.update(tie.members())
        return out

    def has_blind_spot(self, resident: str) -> bool:
        return bool(self.blind_spots.get(resident))


# ---------------------------------------------------------------------
# 许可快照
# ---------------------------------------------------------------------
def permission_snapshot(
    residents: list[dict],
    permission_updates: list[dict],
    as_of: str,
) -> dict[str, Permission]:
    """合并居民初始许可与替换式更新；只取 effective <= as_of 的最新修订。"""
    cutoff = _d(as_of)
    latest: dict[str, dict] = {}
    for update in permission_updates:
        if _d(update["effective"]) <= cutoff:
            old = latest.get(update["resident"])
            if old is None or _d(update["effective"]) >= _d(old["effective"]):
                latest[update["resident"]] = update

    snap: dict[str, Permission] = {}
    for row in residents:
        rid = row["resident"]
        update = latest.get(rid)
        if update is None:
            snap[rid] = Permission(
                rid,
                frozenset(row["allowed_channels"]),
                bool(row["introduce"]),
                as_of,
                None,
            )
        else:
            snap[rid] = Permission(
                rid,
                frozenset(update["allowed_channels"]),
                bool(update["introduce"]),
                as_of,
                update["revision"],
            )
    return snap


# ---------------------------------------------------------------------
# 证据图构建
# ---------------------------------------------------------------------
def _window_start(as_of: str) -> date:
    return _d(as_of) - timedelta(days=OBSERVATION_WINDOW_DAYS - 1)


def build_graph(
    residents: list[dict],
    sessions: list[dict],
    attendance: list[dict],
    relationship_reports: list[dict],
    as_of: str,
) -> EvidenceGraph:
    cutoff = _d(as_of)
    win_start = _window_start(as_of)
    graph = EvidenceGraph(
        residents={r["resident"]: r for r in residents},
        sessions={s["session"]: s for s in sessions},
        as_of=as_of,
    )

    # 1) 确认关系与撤回。撤回目标指向原确认报告，从 effective 起失效。
    # 先建立 target -> 最早生效日映射，保证同一确认有多条撤回记录时也正确。
    withdrawal_effective: dict[str, date] = {}
    for report in relationship_reports:
        if report["state"] != "withdrawn" or not report.get("target"):
            continue
        effective = _d(report["effective"])
        old = withdrawal_effective.get(report["target"])
        if old is None or effective < old:
            withdrawal_effective[report["target"]] = effective

    for report in relationship_reports:
        if report["state"] != "confirmed":
            continue
        if _d(report["effective"]) > cutoff:
            continue
        pair = tuple(sorted((report["a"], report["b"])))
        withdrawn_on = withdrawal_effective.get(report["report"])
        is_withdrawn = withdrawn_on is not None and withdrawn_on <= cutoff
        graph.ties.setdefault(pair, []).append(
            Tie(
                pair[0],
                pair[1],
                SRC_CONFIRMED,
                (report["effective"],),
                (),
                withdrawn=is_withdrawn,
                blocked_from_bridge=is_withdrawn,
            )
        )

    # 2) 签到整理。多候选 token 保留为不确定记录，不落到具体居民。
    identified: list[dict] = []  # 唯一可识别的签到
    pair_groups: dict[tuple[str, str], list[dict]] = {}
    for row in attendance:
        session = row["session"]
        day = graph.sessions[session]["day"]
        complete = bool(graph.sessions[session]["complete"])
        candidates = row["candidates"]
        if len(candidates) != 1:
            # 身份不确定：登记 token 与候选范围；同时给每个候选挂盲区
            graph.ambiguous_tokens.setdefault(row["token"], []).append(
                {
                    "attendance": row["attendance"],
                    "session": session,
                    "day": day,
                    "candidates": tuple(candidates),
                    "observation": row["observation"],
                    "pair_label": row["pair_label"],
                }
            )
            for cand in candidates:
                graph.blind_spots.setdefault(cand, []).append(
                    {
                        "kind": "ambiguous_identity",
                        "attendance": row["attendance"],
                        "session": session,
                        "day": day,
                        "candidates": tuple(candidates),
                    }
                )
            continue
        rid = candidates[0]
        if not complete:
            # 承办点未覆盖全场：该场次是盲区，不能据此推断无联系
            graph.blind_spots.setdefault(rid, []).append(
                {
                    "kind": "incomplete_session",
                    "attendance": row["attendance"],
                    "session": session,
                    "day": day,
                }
            )
        record = {**row, "resident": rid, "day": day, "complete": complete}
        identified.append(record)
        if row["observation"] == "walk_pair" and row["pair_label"] is not None:
            pair_groups.setdefault((session, row["pair_label"]), []).append(record)

    # 3) 明确同行：同场次同 pair_label 恰好两位可识别居民才算同组；
    #    跨至少两个不同自然日才构成活动内持续联系证据。
    walk_pairs: dict[tuple[str, str], dict[str, set[str]]] = {}
    for (_session, _label), members in pair_groups.items():
        if len(members) != 2:
            continue
        pair = tuple(sorted(m["resident"] for m in members))
        bucket = walk_pairs.setdefault(pair, {"days": set(), "sessions": set()})
        for member in members:
            bucket["days"].add(member["day"])
            bucket["sessions"].add(member["session"])

    for pair, bucket in walk_pairs.items():
        days = sorted(d for d in bucket["days"] if win_start <= _d(d) <= cutoff)
        if len(set(days)) < 2:
            continue
        existing = graph.ties.get(pair, [])
        blocked = any(t.blocked_from_bridge for t in existing)
        graph.ties.setdefault(pair, []).append(
            Tie(
                pair[0],
                pair[1],
                SRC_OBSERVED,
                tuple(sorted(bucket["days"])),
                tuple(sorted(bucket["sessions"])),
                blocked_from_bridge=blocked,
            )
        )

    # 4) 同场仅为接触机会（只用可识别签到；不完整场次内的同场也不采信）。
    by_session: dict[str, list[dict]] = {}
    for record in identified:
        if not record["complete"]:
            continue
        if not (win_start <= _d(record["day"]) <= cutoff):
            continue
        by_session.setdefault(record["session"], []).append(record)
    for session, records in by_session.items():
        day = graph.sessions[session]["day"]
        for left, right in combinations(sorted(records, key=lambda r: r["resident"]), 2):
            pair = tuple(sorted((left["resident"], right["resident"])))
            graph.ties.setdefault(pair, []).append(
                Tie(
                    pair[0],
                    pair[1],
                    SRC_OPPORTUNITY,
                    (day,),
                    (session,),
                )
            )

    return graph


# ---------------------------------------------------------------------
# 三态分类
# ---------------------------------------------------------------------
@dataclass
class Classification:
    state: str
    reasons: list[str]
    blind: bool
    ambiguous_candidates: tuple[str, ...] = ()


def classify(graph: EvidenceGraph) -> dict[str, Classification]:
    """基准分类（不确定记录保持未决）。"""
    connected = graph.connected_residents()
    result: dict[str, Classification] = {}
    for rid, row in graph.residents.items():
        reasons: list[str] = []
        blind = graph.has_blind_spot(rid)
        ambig = tuple(
            sorted({
                cand
                for records in graph.ambiguous_tokens.values()
                for rec in records
                for cand in rec["candidates"]
                if cand == rid
            })
        )
        if rid in connected:
            ties = [
                t
                for t in graph.sustained_ties(include_withdrawn_bridge=True)
                if rid in t.members()
            ]
            for tie in ties:
                label = "确认关系" if tie.source == SRC_CONFIRMED else "跨日同行"
                if tie.blocked_from_bridge:
                    label += "（确认已撤回，不可牵线）"
                reasons.append(f"与{_other(tie, rid)}：{label}")
            result[rid] = Classification(CONNECTED, reasons, blind, ambig)
        elif blind:
            spots = graph.blind_spots[rid]
            kinds = {s["kind"] for s in spots}
            if "incomplete_session" in kinds:
                reasons.append("存在承办点未覆盖全场的场次，不能排除另有联系")
            if "ambiguous_identity" in kinds:
                reasons.append("身份记录含多个候选，联系归属未确认")
            result[rid] = Classification(INSUFFICIENT, reasons, blind, ambig)
        else:
            reasons.append("观测窗口内无持续联系证据，且场次资料完整、身份明确")
            result[rid] = Classification(LACKING, reasons, blind, ambig)
    return result


def optimistic_classify(graph: EvidenceGraph) -> dict[str, str]:
    """乐观边界：身份不确定记录若可能落到本人头上，按存在联系处理。

    只放宽身份不确定性；承办点盲区同样保留为证据不足，因为缺资料无法
    虚构出具体联系人。该函数给出"缺联人数下限/有联系人数上限"。
    """
    base = classify(graph)
    connected = graph.connected_residents()
    out: dict[str, str] = {}
    for rid in graph.residents:
        if rid in connected:
            out[rid] = CONNECTED
            continue
        ambig_hit = any(
            rid in rec["candidates"]
            for records in graph.ambiguous_tokens.values()
            for rec in records
        )
        if ambig_hit:
            out[rid] = CONNECTED  # 不确定范围按有利方向消解
        elif base[rid].state == LACKING:
            out[rid] = LACKING
        else:
            out[rid] = INSUFFICIENT
    return out


def pessimistic_classify(graph: EvidenceGraph) -> dict[str, str]:
    """悲观边界：所有盲区（身份不确定 + 不完整场次）都无法证明有联系。

    给出"缺联人数上限"：没有任何已落定持续证据的人都计为缺联。
    """
    connected = graph.connected_residents()
    return {
        rid: (CONNECTED if rid in connected else LACKING)
        for rid in graph.residents
    }


def _other(tie: Tie, rid: str) -> str:
    return tie.b if tie.a == rid else tie.a


# ---------------------------------------------------------------------
# 分组统计
# ---------------------------------------------------------------------
def group_counts(
    graph: EvidenceGraph,
    classification: dict[str, Classification] | dict[str, str],
) -> dict[tuple, dict[str, int]]:
    """按（街区, 可活动时段, 原小组）统计三态人数。"""
    counts: dict[tuple, dict[str, int]] = {}
    for rid, row in graph.residents.items():
        key = (row["ward"], row["availability"], row["old_group"])
        bucket = counts.setdefault(
            key, {CONNECTED: 0, LACKING: 0, INSUFFICIENT: 0}
        )
        state = (
            classification[rid].state
            if isinstance(classification[rid], Classification)
            else classification[rid]
        )
        bucket[state] += 1
    return dict(sorted(counts.items()))


def tie_origin_split(graph: EvidenceGraph) -> dict[str, list[Tie]]:
    """把活动后新建立的联系与原来就有的联系分开。

    - pre_existing：窗口前已确认（材料中确认报告 effective 均在活动季首日）。
    - new_in_program：无确认关系、仅由跨日同行建立的持续联系。
    撤回对的观察边仍属"活动内证据"，但单列并标明不可牵线。
    """
    pre_existing: list[Tie] = []
    new_in_program: list[Tie] = []
    withdrawn_observed: list[Tie] = []
    seen_pairs: set[tuple[str, str]] = set()
    for tie in graph.pairs(SRC_CONFIRMED):
        seen_pairs.add(tie.members())
        pre_existing.append(tie)
    for tie in graph.pairs(SRC_OBSERVED):
        if tie.members() in seen_pairs:
            withdrawn_observed.append(tie)
        else:
            new_in_program.append(tie)
    return {
        "pre_existing": pre_existing,
        "new_in_program": new_in_program,
        "withdrawn_observed": withdrawn_observed,
    }


def willing_bridge_blocked(graph: EvidenceGraph, permissions: dict[str, Permission]):
    """图上看着挨着、但接触邻居里没有可用牵线人的支持缺口。

    对每位本身没有持续联系的居民：
    - 列出同场接触邻居；
    - 区分"具备牵线条件（有途径、愿意、且有未撤回持续关系可介绍）"与
      "看似挨着但桥梁不可用（不愿牵线、无许可、或唯一关系已撤回）"；
    - 当没有任何可用牵线人时给出缺口，并逐条说明受阻原因。
    """
    blocked = []
    for rid in graph.residents:
        if rid in graph.connected_residents():
            continue
        neighbors = graph.opportunity_neighbors(rid)
        if not neighbors:
            continue
        usable: dict[str, str] = {}
        unusable: dict[str, str] = {}
        for neighbor in sorted(neighbors):
            perm = permissions[neighbor]
            if not perm.reachable:
                unusable[neighbor] = "现行许可已无联络途径"
            elif not perm.introduce:
                unusable[neighbor] = "本人不愿牵线"
            elif rid in graph.bridgeable_neighbors(neighbor):
                usable[neighbor] = "可经未撤回的持续关系牵线"
            else:
                # 愿意且有许可，但与该居民之间只有同场接触（或关系已撤回）
                tie_blocked = any(
                    rid in t.members() and t.blocked_from_bridge
                    for t in graph.ties.get(tuple(sorted((rid, neighbor))), [])
                )
                unusable[neighbor] = (
                    "原有确认关系已撤回，不能再作桥梁"
                    if tie_blocked
                    else "仅有同场接触机会，没有可介绍的持续关系"
                )
        if not usable:
            blocked.append(
                {
                    "resident": rid,
                    "opportunity_neighbors": tuple(sorted(neighbors)),
                    "blocked_reasons": unusable,
                    "reason": "接触邻居中没有具备可用桥梁的牵线人，需另行支持",
                }
            )
    return blocked


def iter_state(
    classification: dict[str, Classification] | dict[str, str], state: str
) -> Iterable[str]:
    for rid, item in classification.items():
        current = item.state if isinstance(item, Classification) else item
        if current == state:
            yield rid
