"""Directed water network and capacity-based supply assessment."""

from collections import defaultdict, deque
from dataclasses import dataclass
from types import MappingProxyType


def quantity(value, minimum=0):
    if type(value) is not int or value < minimum:
        raise ValueError(f"expected an integer quantity >= {minimum}")
    return value


@dataclass(frozen=True)
class Pipe:
    id: str
    inlet: str
    outlet: str
    capacity: int
    valve: str | None = None
    zone: str | None = None


@dataclass(frozen=True)
class Source:
    id: str
    node: str
    capacity: int


@dataclass(frozen=True)
class Customer:
    id: str
    node: str
    minimum: int
    permitted_sources: frozenset[str]
    critical: bool = False


@dataclass(frozen=True)
class HydraulicState:
    valve_positions: tuple[tuple[str, bool | None], ...]
    cut_zones: frozenset[str] = frozenset()

    def with_positions(self, updates):
        positions = dict(self.valve_positions)
        positions.update(updates)
        return HydraulicState(tuple(sorted(positions.items())), self.cut_zones)


@dataclass(frozen=True)
class Supply:
    available: int
    minimum: int

    @property
    def shortage(self):
        return max(0, self.minimum - self.available)

    @property
    def supplied(self):
        return self.shortage == 0


def _index(records):
    result = {}
    for record in records:
        if not record.id or record.id in result:
            raise ValueError(f"missing or duplicate identifier: {record.id!r}")
        result[record.id] = record
    return MappingProxyType(result)


class Network:
    def __init__(self, pipes, sources, customers):
        self.pipes = _index(pipes)
        self.sources = _index(sources)
        self.customers = _index(
            Customer(c.id, c.node, c.minimum, frozenset(c.permitted_sources), c.critical)
            for c in customers
        )
        self.valves = frozenset(p.valve for p in self.pipes.values() if p.valve is not None)
        self.zones = frozenset(p.zone for p in self.pipes.values() if p.zone is not None)
        for asset in (*self.pipes.values(), *self.sources.values()):
            quantity(asset.capacity, 1)
        for customer in self.customers.values():
            quantity(customer.minimum, 1)
            if not customer.permitted_sources <= self.sources.keys():
                raise ValueError(f"unknown permitted source for {customer.id}")

    def state(self, positions=None, cut_zones=()):
        positions = {} if positions is None else dict(positions)
        cut_zones = frozenset(cut_zones)
        if positions.keys() - self.valves or cut_zones - self.zones:
            raise ValueError("unknown valve or pressure zone")
        if any(value is not None and type(value) is not bool for value in positions.values()):
            raise ValueError("valve position must be True, False or None")
        return HydraulicState(tuple((v, positions.get(v)) for v in sorted(self.valves)), cut_zones)

    def open_pipes(self, state):
        positions = dict(state.valve_positions)
        return tuple(p for p in self.pipes.values() if p.zone not in state.cut_zones
                     and (p.valve is None or positions.get(p.valve) is True))

    def reachable(self, starts, pipes):
        outgoing = defaultdict(list)
        for pipe in pipes:
            outgoing[pipe.inlet].append(pipe.outlet)
        visited = set(starts)
        pending = deque(visited)
        while pending:
            for node in outgoing[pending.popleft()]:
                if node not in visited:
                    visited.add(node)
                    pending.append(node)
        return frozenset(visited)

    def assess(self, state):
        """Compute each customer's maximum feasible draw from its permitted sources."""
        pipes = self.open_pipes(state)
        return {
            c.id: Supply(_max_flow(pipes, (self.sources[s] for s in sorted(c.permitted_sources)),
                                   c.node), c.minimum)
            for c in self.customers.values()
        }


def _max_flow(pipes, sources, sink):
    origin = object()
    residual = defaultdict(lambda: defaultdict(int))
    for inlet, outlet, capacity in [(p.inlet, p.outlet, p.capacity) for p in pipes] + [
        (origin, s.node, s.capacity) for s in sources
    ]:
        residual[inlet][outlet] += capacity
        residual[outlet].setdefault(inlet, 0)
    total = 0
    while True:
        parent = {origin: None}
        pending = deque([origin])
        while pending and sink not in parent:
            node = pending.popleft()
            for neighbor, remaining in residual[node].items():
                if remaining > 0 and neighbor not in parent:
                    parent[neighbor] = node
                    pending.append(neighbor)
        if sink not in parent:
            return total
        path = []
        node = sink
        while node is not origin:
            previous = parent[node]
            path.append((previous, node))
            node = previous
        amount = min(residual[a][b] for a, b in path)
        for a, b in path:
            residual[a][b] -= amount
            residual[b][a] += amount
        total += amount
