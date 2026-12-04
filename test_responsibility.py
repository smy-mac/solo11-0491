"""管网停水责任单：签单、现场记录更正与差额补单的本地 unittest。

所有场景都通过 ``waterworks.operations.Operations`` 的公开作业入口驱动：
submit/approve/handoff/isolate 走原有工单门槛，observe_valve/reopen_valve
带显式整数分钟与事件号，再用 sign_responsibility_sheet /
correct_responsibility_record / issue_responsibility_supplement 完成签单、
更正和补单。

本供水所固定采用“按生效先后的顺序边际”规则（任务允许的第一种做法，
串联标准场景下甲 8、乙 8）：每个左闭右开分钟区间内，把当时最后写入且
仍不可用的控制按归责对象分组，按各组当前生效写入的提交先后排序，依次
叠加到开账基线状态上，每户每次评估的缺口增量就是该组在该区间的份额。
重叠分钟 [2, 3) 由工单甲承担：甲在第 1 分钟的隔离是第一条、也是当时
唯一切断串联水路的成功写入，到第 2 分钟乙报告下游阀关闭时，串联户的
缺口已经是 4，乙这道各自足以断水的阀在该分钟没有再增加缺口（顺序边际
为 0）；因此“先已截断供水的一方”承担重叠时段，乙从第 3 分钟甲实际
重开上游阀、自己的下游阀成为唯一断水控制的 [3, 4) 区间起开始承担。
第二种 Shapley 换序平均规则会把重叠分钟拆成各 2（全窗甲 6、乙 10），
本所不提供策略开关，固定使用上述规则。
"""

import unittest

from waterworks.demo import run_demo
from waterworks.network import Customer, Network, Pipe, Source
from waterworks.operations import (
    ResponsibilityError,
    UnconfirmedSupply,
    Operations,
)


def series_network(*, critical=False, capacity=4):
    """单一最低需求 4 的串联管路：许可水源与两段管道容量均为 4。"""
    return Network(
        pipes=[
            Pipe('up-line', 'S', 'M', capacity, 'V-up'),
            Pipe('down-line', 'M', 'C', capacity, 'V-down'),
        ],
        sources=[Source('src', 'S', capacity)],
        customers=[Customer('house', 'C', 4, frozenset({'src'}), critical=critical)],
    )


def parallel_network(*, branch_capacity=4):
    """两条各自能独供 4 的并联管路，V-up 在甲支、V-down 在乙支。"""
    return Network(
        pipes=[
            Pipe('jia-line', 'S', 'C', branch_capacity, 'V-up'),
            Pipe('yi-line', 'S', 'C', branch_capacity, 'V-down'),
        ],
        sources=[Source('src', 'S', branch_capacity)],
        customers=[Customer('house', 'C', 4, frozenset({'src'}))],
    )


def fresh_ops(network):
    return Operations(network, network.state({v: True for v in network.valves}))


def run_standard_actions(ops):
    """第 1..5 分钟的标准动作序列，返回五条历史记录。"""
    ops.submit('JIA', valves=['V-up'])
    ops.approve('JIA', 'duty-officer')
    ops.handoff('JIA', 'crew-jia')
    ops.isolate('JIA', 'crew-jia', minute=1)                       # R1 甲隔离上游阀
    ops.observe_valve('V-down', False, 'inspector-yi',            # R2 乙报告下游关闭
                      minute=2, event='YI-EVT')
    ops.reopen_valve('JIA', 'V-up', 'crew-jia', minute=3)        # R3 甲重开上游
    ops.observe_valve('V-down', False, 'inspector-yi',            # R4 乙再次核实（同位独立记录）
                      minute=4, event='YI-EVT')
    ops.observe_valve('V-down', True, 'inspector-yi',             # R5 观测到下游开启
                      minute=5, event='YI-EVT')
    return ops.responsibility_records()


def share_map(charge):
    return {share.owner: share.amount for share in charge.shares}


class SeriesResponsibilityTests(unittest.TestCase):
    def setUp(self):
        self.ops = fresh_ops(series_network())
        self.ops.open_responsibility_account(start_minute=1)

    def test_history_records_only_successful_writes_with_attribution(self):
        records = run_standard_actions(self.ops)
        self.assertEqual([r.record_id for r in records], ['R1', 'R2', 'R3', 'R4', 'R5'])
        self.assertEqual([r.minute for r in records], [1, 2, 3, 4, 5])
        self.assertEqual(
            [(r.origin, r.owner, r.action, r.control, r.reported_value) for r in records],
            [
                ('work_order', 'JIA', 'isolate', 'V-up', False),
                ('field_event', 'YI-EVT', 'observe', 'V-down', False),
                ('work_order', 'JIA', 'reopen', 'V-up', True),
                ('field_event', 'YI-EVT', 'observe', 'V-down', False),
                ('field_event', 'YI-EVT', 'observe', 'V-down', True),
            ],
        )
        # 第 4 分钟的重复核定没有改变阀位，仍是一条独立记录。
        self.assertIsNot(records[3], records[1])
        self.assertEqual(records[3].record_id, 'R4')
        self.assertFalse(records[3].corrected)

    def test_series_sheet_effect_order_shares_eight_and_eight(self):
        run_standard_actions(self.ops)
        sheet = self.ops.sign_responsibility_sheet(1, 5)

        # 左闭右开 [1,5) = 四个分钟区间；单位是缺口单位×分钟，不是升。
        self.assertEqual((sheet.start_minute, sheet.end_minute), (1, 5))
        self.assertEqual(sheet.total, 16)
        self.assertEqual(sheet.customer_totals, {'house': 16})
        self.assertEqual(sheet.owner_totals, {'JIA': 8, 'YI-EVT': 8})
        self.assertEqual(sheet.share_of('JIA'), 8)
        self.assertEqual(sheet.share_of('YI-EVT'), 8)

        # 每户的区间可查：四个区间相对开账状态的新增缺口都是 4。
        charges = sheet.intervals_for('house')
        self.assertEqual([c.minute for c in charges], [1, 2, 3, 4])
        self.assertEqual([c.increment for c in charges], [4, 4, 4, 4])
        for charge in charges:
            self.assertEqual(charge.duration, 1)
            self.assertEqual(charge.baseline_shortage, 0)
            self.assertEqual(charge.allocated, charge.increment * charge.duration)
            self.assertTrue(all(s.amount >= 0 for s in charge.shares))

        # 重叠分钟 [2,3)：甲的上游阀在第 1 分钟已先截断唯一串联通路，
        # 乙第 2 分钟报告的下游关闭在该分钟没有加重缺口，顺序边际为 0，
        # 所以重叠这一分钟（4 个缺口单位×1 分钟）全部由甲承担。
        overlap = sheet.charge('house', 2)
        self.assertEqual(overlap.increment, 4)
        self.assertEqual(share_map(overlap), {'JIA': 4, 'YI-EVT': 0})

        # [1,2) 只有甲的隔离生效；[3,4) 甲已重开，只剩乙的下游关闭；
        # [4,5) 乙的第 4 分钟再次核定（最后写入）仍是关闭，仍由乙承担。
        self.assertEqual(share_map(sheet.charge('house', 1)), {'JIA': 4})
        self.assertEqual(share_map(sheet.charge('house', 3)), {'YI-EVT': 4})
        self.assertEqual(share_map(sheet.charge('house', 4)), {'YI-EVT': 4})

        # 单据可按编号回查，且签发后是不可变快照。
        self.assertIs(self.ops.responsibility_sheet(sheet.sheet_id), sheet)
        self.assertEqual(len(self.ops.responsibility_sheets()), 1)

    def test_correction_reissues_differential_supplement_and_keeps_original(self):
        run_standard_actions(self.ops)
        original = self.ops.sign_responsibility_sheet(1, 5)

        # 按记录编号把第 2 分钟的现场观测 R2 更正为开启。
        corrected = self.ops.correct_observation('R2', True, actor='duty-officer')
        self.assertEqual(corrected.record_id, 'R2')
        self.assertTrue(corrected.corrected)
        self.assertEqual(corrected.effective_value, True)

        # 更正只修订 R2 的历史效力：R4 的再次核定原样保留，工单记录不动。
        records = self.ops.responsibility_records()
        by_id = {r.record_id: r for r in records}
        self.assertEqual(by_id['R2'].effective_value, True)
        self.assertEqual(by_id['R2'].reported_value, False)
        self.assertEqual((by_id['R4'].reported_value, by_id['R4'].effective_value),
                         (False, False))
        self.assertFalse(by_id['R4'].corrected)
        self.assertEqual(by_id['R1'].effective_value, False)
        self.assertEqual(by_id['R3'].effective_value, True)

        # 更正不得改动当下阀位，更正后实时供水依然正常（需求 4，可供 4）。
        live_positions = dict(self.ops.state.valve_positions)
        self.assertEqual(live_positions['V-up'], True)
        self.assertEqual(live_positions['V-down'], True)
        live = self.ops.supply()['house']
        self.assertEqual(live.available, 4)
        self.assertEqual(live.shortage, 0)
        self.assertTrue(live.supplied)

        # 原单仍按签发时的数值查阅：甲 8、乙 8、总额 16，重叠分钟仍是甲 4/乙 0。
        self.assertEqual(original.owner_totals, {'JIA': 8, 'YI-EVT': 8})
        self.assertEqual(original.total, 16)
        self.assertEqual(share_map(original.charge('house', 2)),
                         {'JIA': 4, 'YI-EVT': 0})
        self.assertIs(self.ops.responsibility_sheet('SHEET-001'), original)

        # 补单按已签出数值给出有符号差额：甲 0、乙 -4，合计 -4。
        supplement = self.ops.issue_responsibility_supplement()
        self.assertEqual(supplement.basis_sheet_id, original.sheet_id)
        self.assertEqual({d.owner: d.amount for d in supplement.deltas},
                         {'JIA': 0, 'YI-EVT': -4})
        self.assertEqual(supplement.total_delta, -4)
        self.assertEqual(supplement.delta_of('YI-EVT'), -4)

        # 更正后重算的区间事实：[2,3) 改由甲独自承担（R2 已视为开启），
        # [3,4) 无缺供，[4,5) 仍由乙的 R4 承担 4；重算合计甲 8、乙 4。
        recomputed = supplement.recomputed
        self.assertEqual(recomputed.owner_totals, {'JIA': 8, 'YI-EVT': 4})
        self.assertEqual(recomputed.total, 12)
        self.assertEqual(recomputed.charge('house', 2).increment, 4)
        self.assertEqual(share_map(recomputed.charge('house', 2)), {'JIA': 4})
        self.assertEqual(recomputed.charge('house', 3).increment, 0)
        self.assertEqual(share_map(recomputed.charge('house', 3)), {})
        self.assertEqual(recomputed.charge('house', 4).increment, 4)
        self.assertEqual(share_map(recomputed.charge('house', 4)), {'YI-EVT': 4})

        # 没有新更正时再签补单，返回同一张补单，不重复补这笔差额。
        again = self.ops.issue_responsibility_supplement()
        self.assertIs(again, supplement)
        self.assertEqual(len(self.ops.responsibility_supplements()), 1)
        self.assertEqual(again.total_delta, -4)

        # 更正后实时供水仍然正常（补单与记账均不触碰运行状态）。
        self.assertEqual(self.ops.supply()['house'].shortage, 0)

    def test_correction_accepts_integer_sequence_reference(self):
        run_standard_actions(self.ops)
        self.ops.sign_responsibility_sheet(1, 5)
        corrected = self.ops.correct_responsibility_record(2, True)
        self.assertEqual(corrected.record_id, 'R2')
        supplement = self.ops.issue_supplement()
        self.assertEqual(supplement.total_delta, -4)

    def test_correct_unknown_record_rejected(self):
        run_standard_actions(self.ops)
        with self.assertRaises(ResponsibilityError):
            self.ops.correct_observation('R99', True)


class ParallelResponsibilityTests(unittest.TestCase):
    def test_parallel_redundant_branches_total_is_four_not_eight(self):
        ops = fresh_ops(parallel_network())
        ops.open_responsibility_account(start_minute=1)
        run_standard_actions(ops)
        sheet = ops.sign_responsibility_sheet(1, 5)

        # 只有 [2,3) 两个支阀同时关闭时缺供 4；其余分钟至少一条独供 4 的支路完好。
        increments = {c.minute: c.increment for c in sheet.intervals_for('house')}
        self.assertEqual(increments, {1: 0, 2: 4, 3: 0, 4: 0})
        self.assertEqual(sheet.total, 4)

        # 不能因为“分别撤掉任一责任方都能通水”就把两方各记 4。
        # 固定的生效先后规则下：甲第 1 分钟只切断自己的冗余支路，缺口边际为 0；
        # 乙第 2 分钟关闭另一支路才形成全部 4 的新增缺口，故 [2,3) 的 4 归乙。
        self.assertEqual(sheet.owner_totals, {'JIA': 0, 'YI-EVT': 4})
        overlap = sheet.charge('house', 2)
        self.assertEqual(share_map(overlap), {'JIA': 0, 'YI-EVT': 4})
        for charge in sheet.intervals:
            self.assertEqual(charge.allocated, charge.increment * charge.duration)
            self.assertTrue(all(s.amount >= 0 for s in charge.shares))


class JointControlTests(unittest.TestCase):
    def test_gap_appearing_only_from_several_controls_is_allocated_exactly(self):
        # 两条并联支路各容 2，户需求 4：任关一道缺 2，两道都关缺 4。
        network = Network(
            pipes=[Pipe('branch-a', 'S', 'C', 2, 'Va'),
                   Pipe('branch-b', 'S', 'C', 2, 'Vb')],
            sources=[Source('src', 'S', 4)],
            customers=[Customer('house', 'C', 4, frozenset({'src'}))],
        )
        ops = fresh_ops(network)
        ops.open_responsibility_account(start_minute=0)
        ops.submit('ORDER-A', valves=['Va'])
        ops.approve('ORDER-A', 'duty')
        ops.handoff('ORDER-A', 'crew')
        ops.isolate('ORDER-A', 'crew', minute=1)
        ops.observe_valve('Vb', False, 'field', minute=2, event='EVT-B')
        sheet = ops.sign_responsibility_sheet(1, 3)

        self.assertEqual(sheet.total, 6)  # [1,2): 2；[2,3): 4
        first = sheet.charge('house', 1)
        second = sheet.charge('house', 2)
        self.assertEqual((first.increment, share_map(first)), (2, {'ORDER-A': 2}))
        self.assertEqual((second.increment, share_map(second)),
                         (4, {'ORDER-A': 2, 'EVT-B': 2}))
        self.assertEqual(sheet.owner_totals, {'ORDER-A': 4, 'EVT-B': 2})
        for charge in sheet.intervals:
            self.assertEqual(charge.allocated, charge.increment)


class UnknownValveTests(unittest.TestCase):
    def test_unknown_observed_position_keeps_pipe_unavailable(self):
        network = Network(
            pipes=[Pipe('only-line', 'S', 'C', 4, 'Vu')],
            sources=[Source('src', 'S', 4)],
            customers=[Customer('house', 'C', 4, frozenset({'src'}))],
        )
        ops = fresh_ops(network)
        ops.open_responsibility_account(start_minute=0)
        ops.observe_valve('Vu', None, 'field', minute=1, event='EVT-LOST')
        sheet = ops.sign_responsibility_sheet(1, 2)
        self.assertEqual(sheet.total, 4)
        self.assertEqual(sheet.owner_totals, {'EVT-LOST': 4})
        self.assertEqual(sheet.charge('house', 1).shortage, 4)


class ZoneAndReworkTests(unittest.TestCase):
    def test_zone_isolation_and_reconnection_are_booked_by_order(self):
        network = Network(
            pipes=[Pipe('z-feed', 'S', 'C', 4, zone='Z1')],
            sources=[Source('src', 'S', 4)],
            customers=[Customer('house', 'C', 4, frozenset({'src'}))],
        )
        ops = fresh_ops(network)
        ops.open_responsibility_account(start_minute=0)
        ops.submit('ZONE-JOB', zones=['Z1'])
        ops.approve('ZONE-JOB', 'duty')
        ops.handoff('ZONE-JOB', 'crew-z')
        ops.isolate('ZONE-JOB', 'crew-z', minute=1)
        ops.reconnect_zone('ZONE-JOB', 'Z1', 'crew-z', minute=2)
        records = ops.responsibility_records()
        self.assertEqual(
            [(r.action, r.control_type, r.control, r.effective_value) for r in records],
            [('isolate', 'zone', 'Z1', True), ('reconnect', 'zone', 'Z1', False)],
        )
        sheet = ops.sign_responsibility_sheet(1, 3)
        self.assertEqual({c.minute: c.increment for c in sheet.intervals_for('house')},
                         {1: 4, 2: 0})
        self.assertEqual(sheet.owner_totals, {'ZONE-JOB': 4})

    def test_successful_rework_writes_a_new_order_record(self):
        ops = fresh_ops(series_network())
        ops.open_responsibility_account(start_minute=0)
        ops.submit('JIA', valves=['V-up'])
        ops.approve('JIA', 'duty')
        ops.handoff('JIA', 'crew-jia')
        ops.isolate('JIA', 'crew-jia', minute=1)
        ops.reopen_valve('JIA', 'V-up', 'crew-jia', minute=2)
        ops.rework('JIA', 'up-line', 'crew-jia', 'replace fitting', minute=3)
        actions = [(r.record_id, r.minute, r.action, r.effective_value)
                   for r in ops.responsibility_records()]
        self.assertEqual(actions, [
            ('R1', 1, 'isolate', False),
            ('R2', 2, 'reopen', True),
            ('R3', 3, 'rework', False),
        ])
        sheet = ops.sign_responsibility_sheet(1, 4)
        self.assertEqual([c.increment for c in sheet.intervals_for('house')], [4, 0, 4])
        self.assertEqual(sheet.owner_totals, {'JIA': 8})


class SameMinuteOrderingTests(unittest.TestCase):
    def test_same_minute_records_take_effect_in_submission_order(self):
        ops = fresh_ops(series_network())
        ops.open_responsibility_account(start_minute=0)
        # 工单申报范围额外带上了下游管段 down-line，但甲实际只隔离自己的 V-up；
        # 责任历史只能来自实际成功写入，不能把申报范围当成停水记录。
        ops.submit('JIA', valves=['V-up'], segments=['down-line'])
        ops.approve('JIA', 'duty')
        ops.handoff('JIA', 'crew-jia')
        # 同一分钟 1 内先提交甲的隔离，再提交乙的现场观测。
        ops.isolate('JIA', 'crew-jia', minute=1)
        ops.observe_valve('V-down', False, 'insp', minute=1, event='YI')
        records = ops.responsibility_records()
        self.assertEqual([(r.seq, r.owner, r.control) for r in records],
                         [(1, 'JIA', 'V-up'), (2, 'YI', 'V-down')])
        # 申报了 down-line 并不产生 V-down 的工单写入。
        self.assertTrue(all(not (r.origin == 'work_order' and r.control == 'V-down')
                            for r in records))
        sheet = ops.sign_responsibility_sheet(1, 2)
        overlap = sheet.charge('house', 1)
        # 同分钟按成功提交顺序：甲的写入 seq 在前，顺序边际把整份缺口记给甲，
        # 乙的同分钟报告边际为 0。
        self.assertEqual(overlap.increment, 4)
        self.assertEqual(share_map(overlap), {'JIA': 4, 'YI': 0})
        self.assertEqual(sheet.owner_totals, {'JIA': 4, 'YI': 0})


class AccountGateTests(unittest.TestCase):
    def test_opening_requires_all_valves_confirmed_open_and_zones_connected(self):
        network = series_network()
        ops = fresh_ops(network)
        ops.observe_valve('V-up', False, 'field')  # 未开账的普通作业实例
        with self.assertRaises(ResponsibilityError):
            ops.open_responsibility_account(start_minute=0)
        self.assertIsNone(ops.responsibility_account)

        # 分区仍处于切断状态时也不允许开账。
        zone_network = Network(
            pipes=[Pipe('z-line', 'S', 'C', 4, zone='Z1')],
            sources=[Source('src', 'S', 4)],
            customers=[Customer('house', 'C', 4, frozenset({'src'}))],
        )
        zone_ops = Operations(zone_network, zone_network.state({}, cut_zones=['Z1']))
        with self.assertRaises(ResponsibilityError):
            zone_ops.open_responsibility_account(start_minute=0)
        self.assertIsNone(zone_ops.responsibility_account)

        good = fresh_ops(series_network())
        account = good.open_responsibility_account(start_minute=7)
        self.assertEqual(account.start_minute, 7)
        with self.assertRaises(ResponsibilityError):
            good.open_responsibility_account(start_minute=8)
        with self.assertRaises(ResponsibilityError):
            good.sign_responsibility_sheet(5, 6)  # 早于开账起始分钟

    def test_rejected_actions_create_no_history_and_advance_nothing(self):
        # 关键用户临供门槛拒绝隔离：不得产生历史记录，当下状态也不变。
        ops = fresh_ops(series_network(critical=True))
        ops.open_responsibility_account(start_minute=1)
        ops.submit('JIA', valves=['V-up'])
        ops.approve('JIA', 'duty')
        ops.handoff('JIA', 'crew-jia')
        with self.assertRaises(UnconfirmedSupply) as failure:
            ops.isolate('JIA', 'crew-jia', minute=1)
        self.assertEqual(failure.exception.missing, {'house': 4})
        self.assertEqual(ops.responsibility_records(), ())
        self.assertEqual(ops.state, ops.responsibility_account.baseline_state)

        # 班组不符同样被原入口拒绝，仍无记录。
        with self.assertRaises(ValueError):
            ops.isolate('JIA', 'wrong-crew', minute=1)
        self.assertEqual(ops.responsibility_records(), ())

        # 未知阀位的现场观测被原入口拒绝，不产生记录。
        with self.assertRaises(ValueError):
            ops.observe_valve('NO-SUCH-VALVE', False, 'field', minute=2, event='E')
        self.assertEqual(ops.responsibility_records(), ())

        # 已开账后缺显式分钟或事件号的观测被记账门槛拒绝。
        with self.assertRaises(ResponsibilityError):
            ops.observe_valve('V-down', False, 'field')
        with self.assertRaises(ResponsibilityError):
            ops.observe_valve('V-down', False, 'field', minute=2)  # 缺事件号
        self.assertEqual(ops.responsibility_records(), ())

        # 门槛全部通过后的成功隔离才写入 R1（用非关键网络走完整公开入口）。
        ok = fresh_ops(series_network())
        ok.open_responsibility_account(start_minute=1)
        ok.submit('JIA', valves=['V-up'])
        ok.approve('JIA', 'duty')
        ok.handoff('JIA', 'crew-jia')
        ok.isolate('JIA', 'crew-jia', minute=1)
        self.assertEqual([r.record_id for r in ok.responsibility_records()], ['R1'])

    def test_accounting_is_opt_in_and_legacy_instance_keeps_behavior(self):
        # 没有启用记账的 Operations 实例照常使用，新增参数也不产生记录。
        ops = fresh_ops(series_network())
        self.assertIsNone(ops.responsibility_account)
        ops.observe_valve('V-up', False, 'field', minute=9, event='E')
        self.assertEqual(ops.responsibility_records(), ())
        self.assertEqual(ops.supply()['house'].shortage, 4)
        # 示范流程（含临供结算）不受新功能影响。
        settlement = run_demo()
        self.assertEqual(settlement.water[0].shortfall, 1)


if __name__ == '__main__':
    unittest.main()
