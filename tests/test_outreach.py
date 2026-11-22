"""outreach 业务规则测试：用最小合成夹具验证每条规则，另含真实资料集成测试。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from inspect_inputs import read_tables
from outreach.cli import analyze
from outreach.invitations import triage
from outreach.model import (
    CONNECTED,
    INSUFFICIENT,
    LACKING,
    SRC_CONFIRMED,
    SRC_OBSERVED,
    SRC_OPPORTUNITY,
    build_graph,
    classify,
    optimistic_classify,
    pessimistic_classify,
    permission_snapshot,
    tie_origin_split,
    willing_bridge_blocked,
)
from outreach.planning import (
    build_ledger,
    eligible_hosts,
    independent_estimates,
    load_plans,
    plan_portfolio,
)
from outreach.views import caseworker_view, host_view, operations_view

AS_OF = "2026-08-25"


def resident(rid, ward="north", availability="am", group="craft",
             channels=("caseworker",), introduce=True):
    return {
        "resident": rid,
        "ward": ward,
        "availability": availability,
        "old_group": group,
        "allowed_channels": list(channels),
        "introduce": introduce,
    }


def session(sid, series="together", day="2026-08-10", complete=True):
    return {
        "session": sid,
        "series": series,
        "host": "field",
        "day": day,
        "complete": complete,
    }


def attendance(aid, sid, rid, day_kind="am", observation="co_attendance",
               pair_label=None, candidates=None):
    return {
        "attendance": aid,
        "session": sid,
        "token": rid if candidates is None else f"local-{aid}",
        "candidates": candidates if candidates is not None else [rid],
        "time_kind": day_kind,
        "observation": observation,
        "pair_label": pair_label,
    }


def confirmed(report, a, b, effective="2026-08-03"):
    return {
        "report": report, "a": a, "b": b, "state": "confirmed",
        "effective": effective, "seen_on": effective, "target": None,
    }


def withdrawn(report, target, a, b, effective="2026-08-18"):
    return {
        "report": report, "a": a, "b": b, "state": "withdrawn",
        "effective": effective, "seen_on": "2026-08-22", "target": target,
    }


class EvidenceTests(unittest.TestCase):
    def _build(self, residents, sessions, attendance_rows, reports):
        return build_graph(residents, sessions, attendance_rows, reports, AS_OF)

    def test_co_attendance_is_only_opportunity_even_repeated(self):
        # 同场多次仍只是接触机会，不是持续联系
        residents = [resident("A"), resident("B")]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "A"), attendance("a2", "s1", "B"),
            attendance("a3", "s2", "A"), attendance("a4", "s2", "B"),
        ]
        graph = self._build(residents, sessions, rows, [])
        sources = {t.source for t in graph.ties[("A", "B")]}
        self.assertEqual(sources, {SRC_OPPORTUNITY})
        self.assertNotIn("A", graph.connected_residents())
        self.assertEqual(classify(graph)["A"].state, LACKING)

    def test_walk_pair_across_two_days_is_observed_tie(self):
        residents = [resident("A"), resident("B")]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "A", observation="walk_pair", pair_label="p"),
            attendance("a2", "s1", "B", observation="walk_pair", pair_label="p"),
            attendance("a3", "s2", "A", observation="walk_pair", pair_label="p"),
            attendance("a4", "s2", "B", observation="walk_pair", pair_label="p"),
        ]
        graph = self._build(residents, sessions, rows, [])
        self.assertIn(SRC_OBSERVED, {t.source for t in graph.ties[("A", "B")]})
        self.assertEqual(classify(graph)["A"].state, CONNECTED)

    def test_single_day_walk_pair_is_not_observed_tie(self):
        residents = [resident("A"), resident("B")]
        sessions = [session("s1", day="2026-08-03")]
        rows = [
            attendance("a1", "s1", "A", observation="walk_pair", pair_label="p"),
            attendance("a2", "s1", "B", observation="walk_pair", pair_label="p"),
        ]
        graph = self._build(residents, sessions, rows, [])
        # 单日同组只产生机会边，不产生观察证据边
        self.assertNotIn(
            SRC_OBSERVED,
            {t.source for ts in graph.ties.values() for t in ts},
        )

    def test_unpaired_walk_label_does_not_count(self):
        # 同 label 在同场次只有一位可识别居民，不成对
        residents = [resident("A"), resident("B")]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "A", observation="walk_pair", pair_label="p"),
            attendance("a2", "s2", "A", observation="walk_pair", pair_label="p"),
            attendance("a3", "s1", "B"), attendance("a4", "s2", "B"),
        ]
        graph = self._build(residents, sessions, rows, [])
        self.assertNotIn(SRC_OBSERVED, {t.source for ts in graph.ties.values() for t in ts})

    def test_withdrawn_confirmation_effective_date(self):
        residents = [resident("A"), resident("B"), resident("C")]
        sessions = [session("s1")]
        rows = [attendance("a1", "s1", "C")]
        reports = [
            confirmed("h1", "A", "B", effective="2026-08-03"),
            withdrawn("w1", "h1", "A", "B", effective="2026-08-18"),
        ]
        # 截止日在撤回生效之后：确认边不可作桥梁
        graph = self._build(residents, sessions, rows, reports)
        self.assertEqual(classify(graph)["A"].state, LACKING)
        self.assertEqual(graph.bridgeable_neighbors("A"), set())
        # 撤回生效日之前：确认仍然有效
        graph_before = self._build(residents, sessions, rows, reports)
        # 直接构造一个更早 as_of 的图
        graph_early = build_graph(residents, sessions, rows, reports, "2026-08-17")
        self.assertEqual(classify(graph_early)["A"].state, CONNECTED)
        self.assertIn("B", graph_early.bridgeable_neighbors("A"))

    def test_future_withdrawal_not_yet_effective(self):
        residents = [resident("A"), resident("B")]
        sessions = [session("s1")]
        rows = [attendance("a1", "s1", "A"), attendance("a2", "s1", "B")]
        reports = [
            confirmed("h1", "A", "B", effective="2026-08-03"),
            # 生效日晚于截止日：确认仍然有效
            withdrawn("w1", "h1", "A", "B", effective="2026-09-01"),
        ]
        graph = self._build(residents, sessions, rows, reports)
        self.assertEqual(classify(graph)["A"].state, CONNECTED)
        self.assertIn("B", graph.bridgeable_neighbors("A"))

    def test_multiple_withdrawal_records_earliest_effective_wins(self):
        residents = [resident("A"), resident("B")]
        sessions = [session("s1")]
        rows = [attendance("a1", "s1", "A"), attendance("a2", "s1", "B")]
        reports = [
            confirmed("h1", "A", "B", effective="2026-08-03"),
            withdrawn("w1", "h1", "A", "B", effective="2026-08-20"),
            withdrawn("w2", "h1", "A", "B", effective="2026-08-18"),
        ]
        # 截止日 08-19：最早撤回（08-18）已生效，08-20 那条尚未生效也不影响结论
        graph = build_graph(residents, sessions, rows, reports, "2026-08-19")
        self.assertEqual(graph.bridgeable_neighbors("A"), set())

    def test_withdrawn_pair_kept_connected_via_observed_but_not_bridgeable(self):
        residents = [resident("A"), resident("B")]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "A", observation="walk_pair", pair_label="p"),
            attendance("a2", "s1", "B", observation="walk_pair", pair_label="p"),
            attendance("a3", "s2", "A", observation="walk_pair", pair_label="p"),
            attendance("a4", "s2", "B", observation="walk_pair", pair_label="p"),
        ]
        reports = [
            confirmed("h1", "A", "B"),
            withdrawn("w1", "h1", "A", "B"),
        ]
        graph = self._build(residents, sessions, rows, reports)
        self.assertEqual(classify(graph)["A"].state, CONNECTED)  # 观察证据仍在
        self.assertEqual(graph.bridgeable_neighbors("A"), set())  # 但不可牵线
        split = tie_origin_split(graph)
        self.assertEqual(len(split["withdrawn_observed"]), 1)
        self.assertEqual(split["new_in_program"], [])

    def test_ambiguous_identity_keeps_range_and_blind_spot(self):
        residents = [resident("A"), resident("B"), resident("C")]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "x", candidates=["A", "B"]),
            attendance("a2", "s2", "C"),
        ]
        graph = self._build(residents, sessions, rows, [])
        self.assertTrue(graph.ambiguous_tokens)
        token_record = next(iter(graph.ambiguous_tokens.values()))[0]
        self.assertEqual(token_record["candidates"], ("A", "B"))
        self.assertTrue(graph.has_blind_spot("A"))
        self.assertTrue(graph.has_blind_spot("B"))
        self.assertEqual(classify(graph)["A"].state, INSUFFICIENT)
        self.assertEqual(optimistic_classify(graph)["A"], CONNECTED)
        self.assertEqual(pessimistic_classify(graph)["A"], LACKING)
        # C 资料完整且无联系，明确缺联
        self.assertEqual(classify(graph)["C"].state, LACKING)

    def test_incomplete_session_creates_blind_spot_not_lacking(self):
        residents = [resident("A")]
        sessions = [session("s1", day="2026-08-15", complete=False)]
        rows = [attendance("a1", "s1", "A")]
        graph = self._build(residents, sessions, rows, [])
        self.assertEqual(classify(graph)["A"].state, INSUFFICIENT)
        # 不完整场次内的同场不产生机会边
        self.assertEqual(graph.pairs(SRC_OPPORTUNITY), [])

    def test_observed_tie_is_new_origin_without_confirmation(self):
        residents = [resident("A"), resident("B")]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "A", observation="walk_pair", pair_label="p"),
            attendance("a2", "s1", "B", observation="walk_pair", pair_label="p"),
            attendance("a3", "s2", "A", observation="walk_pair", pair_label="p"),
            attendance("a4", "s2", "B", observation="walk_pair", pair_label="p"),
        ]
        graph = self._build(residents, sessions, rows, [])
        split = tie_origin_split(graph)
        self.assertEqual(len(split["new_in_program"]), 1)
        self.assertEqual(split["pre_existing"], [])


class PermissionTests(unittest.TestCase):
    def test_permission_update_replaces_channels_and_introduce(self):
        residents = [resident("A", channels=("caseworker", "group_host"), introduce=True)]
        updates = [{
            "revision": "p1", "resident": "A", "effective": "2026-08-23",
            "seen_on": "2026-08-24", "allowed_channels": [], "introduce": False,
        }]
        snap = permission_snapshot(residents, updates, AS_OF)
        self.assertFalse(snap["A"].reachable)
        self.assertFalse(snap["A"].introduce)

    def test_future_update_not_applied(self):
        residents = [resident("A")]
        updates = [{
            "revision": "p1", "resident": "A", "effective": "2026-09-01",
            "seen_on": "2026-09-02", "allowed_channels": [], "introduce": False,
        }]
        snap = permission_snapshot(residents, updates, AS_OF)
        self.assertTrue(snap["A"].reachable)

    def test_latest_revision_wins(self):
        residents = [resident("A", channels=("caseworker",))]
        updates = [
            {"revision": "p1", "resident": "A", "effective": "2026-08-20",
             "seen_on": "2026-08-20", "allowed_channels": ["group_host"], "introduce": True},
            {"revision": "p2", "resident": "A", "effective": "2026-08-23",
             "seen_on": "2026-08-24", "allowed_channels": ["caseworker"], "introduce": False},
        ]
        snap = permission_snapshot(residents, updates, AS_OF)
        self.assertEqual(set(snap["A"].allowed_channels), {"caseworker"})
        self.assertFalse(snap["A"].introduce)


def _plans():
    return load_plans([
        {"session": "n1", "plan": "small", "site": "field", "time_kind": "am",
         "capacity": 3, "requires_host": True, "allowed_ward": ["north"]},
        {"session": "n2", "plan": "small", "site": "hall", "time_kind": "pm",
         "capacity": 3, "requires_host": False, "allowed_ward": ["north"]},
    ])


class PlanningTests(unittest.TestCase):
    def setUp(self):
        # H 可牵线；X/Y 缺联；Z 有联系
        self.residents = [
            resident("H", ward="north", availability="am", introduce=True),
            resident("X", ward="north", availability="am", introduce=False),
            resident("Y", ward="north", availability="am", introduce=False),
            resident("Z", ward="north", availability="am", introduce=True),
            resident("P", ward="north", availability="pm", introduce=True),
        ]
        self.sessions = [session("s1", day="2026-08-03")]
        self.attendance_rows = [
            attendance("a1", "s1", "H"), attendance("a2", "s1", "Z"),
        ]
        self.reports = [confirmed("h1", "H", "Z")]
        self.graph = build_graph(
            self.residents, self.sessions, self.attendance_rows, self.reports, AS_OF
        )
        self.perms = permission_snapshot(self.residents, [], AS_OF)
        self.plans = _plans()
        self.ledger = build_ledger([], self.plans, self.graph, self.perms)
        self.base = classify(self.graph)

    def test_requires_host_blocks_session_without_introducer(self):
        # 把所有可牵线人的许可去掉
        for row in self.residents:
            row["introduce"] = False
        perms = permission_snapshot(self.residents, [], AS_OF)
        portfolio = plan_portfolio(
            self.plans, self.graph, perms, self.base, self.ledger,
            target_states=(LACKING,),
        )
        # n1 无人可当介绍人，目标无法在 n1 获得新同伴
        self.assertEqual(portfolio.served_count, 0)

    def test_capacity_includes_host_seat(self):
        plans = load_plans([
            {"session": "n1", "plan": "small", "site": "field", "time_kind": "am",
             "capacity": 2, "requires_host": True, "allowed_ward": ["north"]},
        ])
        portfolio = plan_portfolio(
            plans, self.graph, self.perms, self.base, self.ledger,
            target_states=(LACKING,),
        )
        # 容量 2：介绍人占 1 席，只能再放 1 位目标
        total = sum(len(v["hosts"]) + len(v["guests"]) for v in portfolio.assignments.values())
        self.assertLessEqual(total, 2)
        self.assertEqual(portfolio.served_count, 1)

    def test_same_time_kind_conflict_across_sessions(self):
        # 新增第二个 am 场次，同一批目标不能同时出现在两场
        plans = load_plans([
            {"session": "n1", "plan": "a", "site": "field", "time_kind": "am",
             "capacity": 5, "requires_host": True, "allowed_ward": ["north"]},
            {"session": "n3", "plan": "b", "site": "school", "time_kind": "am",
             "capacity": 5, "requires_host": True, "allowed_ward": ["north"]},
        ])
        portfolio = plan_portfolio(
            plans, self.graph, self.perms, self.base, self.ledger,
            target_states=(LACKING,),
        )
        placed = [r for v in portfolio.assignments.values() for r in v["hosts"] + v["guests"]]
        self.assertEqual(len(placed), len(set(placed)))

    def test_unreachable_resident_cannot_be_placed(self):
        for row in self.residents:
            if row["resident"] == "X":
                row["allowed_channels"] = []
        perms = permission_snapshot(self.residents, [], AS_OF)
        portfolio = plan_portfolio(
            self.plans, self.graph, perms, self.base, self.ledger,
            target_states=(LACKING,),
        )
        for assignment in portfolio.assignments.values():
            self.assertNotIn("X", assignment["hosts"] + assignment["guests"])

    def test_accepted_invitation_holds_seat_and_blocks_double_booking(self):
        history = [
            {"update": "i1a", "invitation": "i1", "session": "n1",
             "resident": "H", "role": "host", "state": "sent", "received_on": "2026-08-20"},
            {"update": "i1b", "invitation": "i1", "session": "n1",
             "resident": "H", "role": "host", "state": "accepted", "received_on": "2026-08-22"},
        ]
        ledger = build_ledger(history, self.plans, self.graph, self.perms)
        self.assertEqual([c.resident for c in ledger.fixed("n1")], ["H"])
        portfolio = plan_portfolio(
            self.plans, self.graph, self.perms, self.base, ledger,
            target_states=(LACKING,),
        )
        # H 固定在 n1，不会再被安排为别的场次介绍人
        self.assertIn("H", portfolio.assignments["n1"]["hosts"])

    def test_declined_invitation_releases_seat(self):
        history = [
            {"update": "i2a", "invitation": "i2", "session": "n1",
             "resident": "X", "role": "guest", "state": "sent", "received_on": "2026-08-20"},
            {"update": "i2b", "invitation": "i2", "session": "n1",
             "resident": "X", "role": "guest", "state": "declined", "received_on": "2026-08-25"},
        ]
        ledger = build_ledger(history, self.plans, self.graph, self.perms)
        self.assertEqual(ledger.fixed("n1"), [])
        actions = triage(self.plans, self.graph, self.perms, ledger)
        self.assertTrue(any(a.action == "release" and a.resident == "X" for a in actions["n1"]))

    def test_stale_sent_invitation_released_without_recontact(self):
        # R07 式：许可更新后 sent 邀请失效
        for row in self.residents:
            if row["resident"] == "H":
                row["allowed_channels"] = []
                row["introduce"] = False
        perms = permission_snapshot(self.residents, [], AS_OF)
        history = [
            {"update": "i3a", "invitation": "i3", "session": "n1",
             "resident": "H", "role": "host", "state": "sent", "received_on": "2026-08-21"},
        ]
        ledger = build_ledger(history, self.plans, self.graph, perms)
        commitment = ledger.commitments[0]
        self.assertFalse(commitment.valid)
        actions = triage(self.plans, self.graph, perms, ledger)
        release = [a for a in actions["n1"] if a.action == "release"]
        self.assertTrue(release)
        # 不会再给 H 生成新的 fill 建议
        self.assertFalse(any(a.resident == "H" and a.action == "fill" for a in actions["n1"]))

    def test_independent_estimates_flag_shared_targets(self):
        # 两个 pm 场次抢同一批人
        plans = load_plans([
            {"session": "n2", "plan": "a", "site": "hall", "time_kind": "pm",
             "capacity": 3, "requires_host": False, "allowed_ward": ["north"]},
            {"session": "n4", "plan": "b", "site": "school", "time_kind": "pm",
             "capacity": 3, "requires_host": False, "allowed_ward": ["north"]},
        ])
        estimates = independent_estimates(
            plans, self.graph, self.perms, self.base, self.ledger
        )
        shared = set(estimates["n2"].get("shared_targets", []))
        self.assertIn("P", shared)  # P 是 pm 且缺联

    def test_ward_and_time_eligibility(self):
        plan = self.plans[0]
        pool = eligible_hosts(plan, self.graph, self.perms)
        self.assertIn("H", pool)
        self.assertNotIn("P", pool)  # pm 居民不符合 am 场次


class TriageTests(unittest.TestCase):
    def test_ambiguous_resident_goes_to_inquire_once(self):
        residents = [
            resident("H", availability="am"),
            resident("A", availability="am"),
            resident("B", availability="am"),
        ]
        sessions = [session("s1", day="2026-08-03"), session("s2", day="2026-08-10")]
        rows = [
            attendance("a1", "s1", "x", candidates=["A", "B"]),
            attendance("a2", "s2", "H"),
        ]
        graph = build_graph(residents, sessions, rows, [], AS_OF)
        perms = permission_snapshot(residents, [], AS_OF)
        plans = load_plans([
            {"session": "n1", "plan": "a", "site": "field", "time_kind": "am",
             "capacity": 5, "requires_host": True, "allowed_ward": ["north"]},
            {"session": "n3", "plan": "b", "site": "school", "time_kind": "am",
             "capacity": 5, "requires_host": True, "allowed_ward": ["north"]},
        ])
        ledger = build_ledger([], plans, graph, perms)
        actions = triage(plans, graph, perms, ledger)
        inquired = [a for acts in actions.values() for a in acts if a.action == "inquire"]
        names = [a.resident for a in inquired]
        self.assertEqual(len(names), len(set(names)))  # 全局只补问一次

    def test_incomplete_session_resident_not_inquired(self):
        residents = [resident("H"), resident("A")]
        sessions = [session("s1", day="2026-08-15", complete=False)]
        rows = [attendance("a1", "s1", "A")]
        graph = build_graph(residents, sessions, rows, [], AS_OF)
        perms = permission_snapshot(residents, [], AS_OF)
        plans = load_plans([
            {"session": "n1", "plan": "a", "site": "field", "time_kind": "am",
             "capacity": 5, "requires_host": True, "allowed_ward": ["north"]},
        ])
        ledger = build_ledger([], plans, graph, perms)
        actions = triage(plans, graph, perms, ledger)
        self.assertFalse(any(a.action == "inquire" for a in actions["n1"]))


class ViewTests(unittest.TestCase):
    def setUp(self):
        self.residents = [
            resident("H", ward="north", availability="am", channels=("caseworker", "group_host")),
            resident("X", ward="north", availability="am", channels=("caseworker",)),
            resident("L", ward="lake", availability="am", channels=("caseworker",)),
        ]
        self.sessions = [session("s1")]
        self.rows = [attendance("a1", "s1", "H"), attendance("a2", "s1", "X")]
        self.graph = build_graph(self.residents, self.sessions, self.rows, [], AS_OF)
        self.perms = permission_snapshot(self.residents, [], AS_OF)
        self.plans = load_plans([
            {"session": "n1", "plan": "a", "site": "field", "time_kind": "am",
             "capacity": 5, "requires_host": True, "allowed_ward": ["north", "lake"]},
        ])
        self.ledger = build_ledger([], self.plans, self.graph, self.perms)
        self.base = classify(self.graph)
        self.portfolio = plan_portfolio(
            self.plans, self.graph, self.perms, self.base, self.ledger,
            target_states=(LACKING, INSUFFICIENT),
        )
        self.actions = triage(self.plans, self.graph, self.perms, self.ledger)

    def test_caseworker_sees_only_own_ward(self):
        view = caseworker_view("north", self.graph, self.perms)
        ids = {c["resident"] for c in view["cases"]}
        self.assertEqual(ids, {"H", "X"})

    def test_caseworker_cross_ward_counterpart_deidentified(self):
        # 给 H 加一个 lake 的确认对象
        reports = [confirmed("h1", "H", "L")]
        graph = build_graph(self.residents, self.sessions, self.rows, reports, AS_OF)
        view = caseworker_view("north", graph, self.perms)
        h_case = next(c for c in view["cases"] if c["resident"] == "H")
        self.assertTrue(any("去标识" in t["with"] for t in h_case["sustained_ties"]))

    def test_host_view_hides_caseworker_only_identities(self):
        view = host_view(
            "n1", self.plans, self.graph, self.perms, self.ledger,
            self.portfolio, self.actions,
        )
        direct = {c["resident"] for c in view["direct_contacts"]}
        self.assertIn("H", direct)
        self.assertNotIn("X", direct)
        self.assertGreaterEqual(view["referral_only_count"], 1)

    def test_operations_view_does_not_grant_new_channels(self):
        view = operations_view(
            self.graph, self.perms, self.ledger, self.actions, self.portfolio
        )
        for invitation in view["invitations"]:
            rid = invitation["resident"]
            self.assertEqual(
                set(invitation["granted_channels"]),
                set(self.perms[rid].allowed_channels),
            )


class BridgeBlockedTests(unittest.TestCase):
    def test_unwilling_single_intermediary_flagged(self):
        residents = [
            resident("A", introduce=False, channels=("caseworker",)),
            resident("B", introduce=False, channels=("caseworker",)),
        ]
        sessions = [session("s1", day="2026-08-03")]
        rows = [attendance("a1", "s1", "A"), attendance("a2", "s1", "B")]
        graph = build_graph(residents, sessions, rows, [], AS_OF)
        perms = permission_snapshot(residents, [], AS_OF)
        blocked = {item["resident"]: item for item in willing_bridge_blocked(graph, perms)}
        self.assertIn("A", blocked)
        self.assertEqual(blocked["A"]["blocked_reasons"]["B"], "本人不愿牵线")

    def test_willing_intermediary_with_active_tie_not_flagged(self):
        residents = [
            resident("A", introduce=False),
            resident("B", introduce=True),
        ]
        sessions = [session("s1", day="2026-08-03")]
        rows = [attendance("a1", "s1", "A"), attendance("a2", "s1", "B")]
        reports = [confirmed("h1", "A", "B")]
        graph = build_graph(residents, sessions, rows, reports, AS_OF)
        perms = permission_snapshot(residents, [], AS_OF)
        blocked = {item["resident"] for item in willing_bridge_blocked(graph, perms)}
        self.assertNotIn("A", blocked)


class RealDataIntegrationTests(unittest.TestCase):
    def setUp(self):
        self.data = Path(__file__).resolve().parents[1] / "data"
        self.result = analyze(self.data, AS_OF)

    def test_expected_totals_on_published_data(self):
        totals = {
            state: sum(1 for c in self.result["classification"].values() if c.state == state)
            for state in (CONNECTED, LACKING, INSUFFICIENT)
        }
        self.assertEqual(totals, {CONNECTED: 26, LACKING: 5, INSUFFICIENT: 17})

    def test_lacking_range_brackets_base(self):
        payload = json.loads(__import__("outreach.cli", fromlist=["render_json"]).render_json(self.result))
        rng = payload["lacking_range"]
        self.assertLessEqual(rng["optimistic"], rng["base"])
        self.assertLessEqual(rng["base"], rng["pessimistic"])

    def test_all_definite_lacking_residents_get_served(self):
        portfolio = self.result["portfolio"]
        lacking = {
            rid for rid, c in self.result["classification"].items() if c.state == LACKING
        }
        served = {rid for ids in portfolio.served.values() for rid in ids}
        self.assertEqual(lacking, served)

    def test_withdrawn_ties_never_bridgeable(self):
        graph = self.result["graph"]
        for rid in graph.residents:
            for neighbor in graph.bridgeable_neighbors(rid):
                pair = tuple(sorted((rid, neighbor)))
                self.assertFalse(
                    any(t.blocked_from_bridge for t in graph.ties[pair])
                )

    def test_capacity_never_exceeded(self):
        tables = read_tables(self.data)
        plans = {p["session"]: p["capacity"] for p in tables["next_sessions"]}
        ledger = self.result["ledger"]
        for sid, capacity in plans.items():
            assignment = self.result["portfolio"].assignments.get(sid, {"hosts": [], "guests": []})
            fixed = {c.resident for c in ledger.fixed(sid)}
            held = {c.resident for c in ledger.held(sid) if c.valid}
            occupied = len(set(assignment["hosts"] + assignment["guests"]) | fixed | held)
            self.assertLessEqual(occupied, capacity)

    def test_no_recontact_for_stale_invitation_resident(self):
        contacted = self.result["contacted"]
        self.assertIn("R07", contacted)  # 失效邀请本人不再被新建议打扰
        for acts in self.result["actions"].values():
            for action in acts:
                if action.action == "fill":
                    self.assertNotIn(action.resident, contacted)


if __name__ == "__main__":
    unittest.main()
