import unittest

from waterworks.demo import build_demo, run_demo
from waterworks.network import Customer, Network, Pipe, Source
from waterworks.operations import Conflict, UnconfirmedSupply


class NetworkTests(unittest.TestCase):
    def test_capacity_direction_and_source_permissions(self):
        network = Network(
            [Pipe('a', 'A', 'J', 4, 'a'), Pipe('b', 'A', 'J', 3),
             Pipe('c', 'B', 'J', 4, zone='east'), Pipe('d', 'J', 'C', 6)],
            [Source('A', 'A', 5), Source('B', 'B', 4)],
            [Customer('both', 'C', 6, {'A', 'B'}), Customer('a', 'J', 6, {'A'}),
             Customer('reverse', 'A', 1, {'B'}), Customer('no-license', 'C', 1, set())],
        )
        supplies = network.assess(network.state({'a': True}))
        self.assertTrue(supplies['both'].supplied)
        self.assertEqual(supplies['a'].available, 5)
        self.assertEqual(supplies['reverse'].available, 0)
        self.assertEqual(supplies['no-license'].available, 0)
        supplies = network.assess(network.state({'a': None}, ['east']))
        self.assertEqual(supplies['both'].shortage, 3)
        with self.assertRaises(ValueError):
            network.state({'a': 1})


class OperationsTests(unittest.TestCase):
    def setUp(self):
        self.ops = build_demo()

    def assign(self, order, **kwargs):
        self.ops.submit(order, **kwargs)
        self.ops.approve(order, 'duty officer')
        return self.ops.handoff(order, 'construction')

    def reserve(self, order, reservation, amount):
        self.ops.reserve(order, reservation, 'clinic', 'reserve', amount)
        self.ops.confirm(reservation)

    def accept(self, order, segment):
        self.ops.flush(order, segment, 'field crew')
        self.ops.report_lab(order, segment, 'laboratory', True)
        return self.ops.verify_valve(order, segment, 'field crew')

    def test_isolation_gates_and_conflicts_at_activation(self):
        ops = self.ops
        self.assign('first', valves=['V1'])
        self.assign('later', valves=['V2'])
        self.assertIn('clinic', ops.order('first').affected)
        old_state = ops.state
        ops.reserve('first', 'r', 'clinic', 'reserve', 3)
        with self.assertRaises(UnconfirmedSupply) as failure:
            ops.isolate('first', 'construction')
        self.assertEqual(failure.exception.missing, {'clinic': 3})
        self.assertEqual(ops.state, old_state)
        ops.confirm('r')
        with self.assertRaises(ValueError):
            ops.isolate('first', 'other crew')
        ops.isolate('first', 'construction')
        live_state = ops.state
        with self.assertRaises(Conflict) as failure:
            ops.isolate('later', 'construction')
        self.assertEqual(failure.exception.orders, ('first',))
        self.assertEqual(ops.state, live_state)
        ops.submit('third', valves=['V2'])
        with self.assertRaises(Conflict):
            ops.approve('third', 'duty officer')
        self.assertEqual(ops.order('later').status, 'assigned')
        self.assertEqual(ops.supply()['clinic'].available, 2)
        ops.cancel('later')
        self.assertEqual(ops.order('later').status, 'cancelled')

    def test_partial_restore_rework_and_evidence_invalidation(self):
        ops = self.ops
        self.assign('job', valves=['V1', 'V2'])
        self.reserve('job', 'r', 5)
        ops.isolate('job', 'construction')
        ops.reopen_valve('job', 'V1', 'field crew')
        self.assertTrue(self.accept('job', 'north-feed').restored)
        with self.assertRaises(ValueError):
            ops.complete('job')
        ops.reopen_valve('job', 'V2', 'field crew')
        with self.assertRaises(ValueError):
            ops.report_lab('job', 'clinic-line', 'laboratory', True)
        self.assertTrue(self.accept('job', 'clinic-line').restored)
        self.assertFalse(ops.report_lab('job', 'clinic-line', 'laboratory', False).restored)
        self.assertIn('laboratory result failed', ops.acceptance('job', 'clinic-line').reasons)
        ops.report_lab('job', 'clinic-line', 'laboratory', True)
        with self.assertRaises(UnconfirmedSupply):
            ops.rework('job', 'north-feed', 'construction', 'replace fitting')
        self.reserve('job', 'r2', 3)
        self.assertFalse(ops.rework('job', 'north-feed', 'construction', 'replace fitting').restored)
        self.assertTrue(ops.acceptance('job', 'clinic-line').restored)  # Open intertie.
        ops.observe_valve('V4', None, 'field crew')
        self.assertIn('no connected source at segment inlet', ops.acceptance('job', 'clinic-line').reasons)
        ops.reopen_valve('job', 'V1', 'field crew')
        self.assertTrue(ops.acceptance('job', 'clinic-line').restored)
        self.assertFalse(ops.acceptance('job', 'north-feed').restored)
        self.accept('job', 'north-feed')
        invalid = ops.invalidate('job', 'clinic-line', 'laboratory', 'sample identifier revoked')
        self.assertFalse(invalid.restored)
        self.assertEqual(invalid.revision, 1)
        self.assertTrue(any('sample identifier revoked' in entry.action for entry in ops.reviews('job')))
        self.accept('job', 'clinic-line')
        self.assertEqual(ops.complete('job').status, 'completed')

    def test_zone_operations_and_followup(self):
        ops = self.ops
        self.assign('north', zones=['north'])
        self.reserve('north', 'r', 5)
        ops.isolate('north', 'construction')
        self.assertEqual(ops.supply()['clinic'].shortage, 5)
        self.assertEqual(ops.supply()['south-homes'].shortage, 0)
        self.assertIn('pressure zone isolated', ops.acceptance('north', 'north-feed').reasons)
        ops.reconnect_zone('north', 'north', 'field crew')
        self.assertEqual(ops.supply()['clinic'].shortage, 0)
        report = ops.settle_event()
        self.assertEqual(report.water[0].outstanding, 5)
        self.assertEqual(report.followups[0].customers, frozenset({'clinic', 'north-homes'}))
        self.assertIn('work order status: active', report.followups[0].reasons)

    def test_delivery_returns_and_settlement(self):
        ops = self.ops
        self.assign('job', valves=['V1'])
        with self.assertRaises(ValueError):
            ops.reserve('job', 'bad', 'north-homes', 'reserve', 1)
        ops.reserve('job', 'r', 'clinic', 'reserve', 4)
        with self.assertRaises(ValueError):
            ops.dispatch('r', 'delivery')
        ops.confirm('r')
        ops.isolate('job', 'construction')
        ops.dispatch('r', 'delivery')
        with self.assertRaises(ValueError):
            ops.deliver('r', 'wrong crew', 1)
        ops.deliver('r', 'delivery', 2)
        with self.assertRaises(ValueError):
            ops.return_water('r', 'plant', 1)
        ops.return_water('r', 'reserve', 2)
        self.assertEqual(ops.backup_available('reserve'), 10)
        ops.reopen_valve('job', 'V1', 'field crew')
        self.accept('job', 'north-feed')
        ops.complete('job')
        settlement = ops.settle_event()
        row, = settlement.water
        self.assertEqual((row.order, row.customer, row.shortfall, row.returned), ('job', 'clinic', 1, 2))
        self.assertTrue(ops.reservations('job')[0].settled)
        self.assertEqual(ops.settle_event(), settlement)
        self.assertEqual(run_demo().water[0].shortfall, 1)


if __name__ == '__main__':
    unittest.main()
