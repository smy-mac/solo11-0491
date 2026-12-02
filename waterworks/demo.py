"""Self-contained demonstration network and a three-crew outage exercise."""

from .network import Customer, Network, Pipe, Source
from .operations import Operations
from .temporary import BackupStock


def build_demo():
    network = Network(
        pipes=[
            Pipe('north-feed', 'plant', 'north', 10, 'V1', 'north'),
            Pipe('clinic-line', 'north', 'clinic', 8, 'V2', 'north'),
            Pipe('south-feed', 'plant', 'south', 6, 'V3', 'south'),
            Pipe('intertie', 'south', 'north', 2, 'V4', 'south'),
        ],
        sources=[Source('plant', 'plant', 16), Source('reserve', 'depot', 12)],
        customers=[
            Customer('clinic', 'clinic', 5, frozenset({'plant', 'reserve'}), critical=True),
            Customer('north-homes', 'north', 3, frozenset({'plant'})),
            Customer('south-homes', 'south', 4, frozenset({'plant'})),
        ],
    )
    return Operations(network, network.state(dict.fromkeys(network.valves, True)),
                      [BackupStock('reserve', 12)])


def run_demo():
    ops = build_demo()
    ops.submit('WO-1', valves=['V1'], segments=['clinic-line'])
    ops.approve('WO-1', 'duty officer')
    ops.handoff('WO-1', 'isolation crew')
    ops.reserve('WO-1', 'R-1', 'clinic', 'reserve', 4)
    ops.confirm('R-1')
    ops.isolate('WO-1', 'isolation crew')
    ops.dispatch('R-1', 'temporary supply crew')
    ops.deliver('R-1', 'temporary supply crew', 2)
    ops.return_water('R-1', 'reserve', 2)
    ops.reopen_valve('WO-1', 'V1', 'restoration crew')
    for segment in ('north-feed', 'clinic-line'):
        ops.verify_valve('WO-1', segment, 'restoration crew')
        ops.flush('WO-1', segment, 'restoration crew')
        ops.report_lab('WO-1', segment, 'laboratory', True)
    ops.complete('WO-1')
    return ops.settle_event()


if __name__ == '__main__':
    print(run_demo())
