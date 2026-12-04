"""Coordinate work orders, field acceptance, and event settlement."""

from collections import defaultdict
from dataclasses import dataclass, replace
from functools import wraps
from threading import RLock

from .temporary import TemporarySupply

RESPONSIBILITY_ORIGIN_ORDER = 'work_order'
RESPONSIBILITY_ORIGIN_EVENT = 'field_event'


class ResponsibilityError(ValueError):
    """A responsibility account, record, sheet or correction is invalid."""


def require_account_minute(minute):
    if type(minute) is not int or isinstance(minute, bool) or minute < 0:
        raise ResponsibilityError('accounting minute must be an explicit non-negative integer')
    return minute


class Conflict(ValueError):
    def __init__(self, orders):
        self.orders = tuple(sorted(orders))
        super().__init__(f"conflicting active orders: {', '.join(self.orders)}")


class UnconfirmedSupply(ValueError):
    def __init__(self, missing):
        self.missing = missing
        super().__init__(f"temporary supply requires confirmation: {missing}")


def synchronized(method):
    @wraps(method)
    def run(self, *args, **kwargs):
        with self._lock:
            return method(self, *args, **kwargs)
    return run


@dataclass(frozen=True)
class WorkOrder:
    id: str
    valves: frozenset[str]
    zones: frozenset[str]
    segments: frozenset[str]
    affected: frozenset[str]
    status: str = 'draft'
    approver: str | None = None
    crew: str | None = None
    temporary_needs: tuple[tuple[str, int], ...] = ()


@dataclass(frozen=True)
class Acceptance:
    order: str
    segment: str
    revision: int = 0
    verified: str | None = None
    flushed: str | None = None
    laboratory: tuple[str, bool] | None = None
    restored: bool = False
    reasons: tuple[str, ...] = ()


@dataclass(frozen=True)
class Review:
    action: str
    actor: str
    acceptance: Acceptance


@dataclass(frozen=True)
class Reconciliation:
    order: str
    customer: str
    required: int
    delivered: int
    returned: int
    outstanding: int

    @property
    def shortfall(self):
        return max(0, self.required - self.delivered)


@dataclass(frozen=True)
class Followup:
    order: str
    customers: frozenset[str]
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class Settlement:
    water: tuple[Reconciliation, ...]
    followups: tuple[Followup, ...]


@dataclass(frozen=True)
class ResponsibilityRecord:
    """One successful control write kept in the responsibility history.

    A repeated field verification of the same valve position is still a new
    record with its own number; corrections only overlay the historical value
    of the single record they target.
    """
    record_id: str
    seq: int
    minute: int
    origin: str  # RESPONSIBILITY_ORIGIN_ORDER or RESPONSIBILITY_ORIGIN_EVENT
    owner: str   # work order id or field event number
    action: str  # isolate / rework / reopen / reconnect / observe
    control_type: str  # 'valve' or 'zone'
    control: str
    reported_value: object  # valve: True/False/None; zone: cut flag bool
    effective_value: object
    corrected: bool = False


@dataclass(frozen=True)
class ResponsibilityShare:
    owner: str
    origin: str
    amount: int  # shortage units multiplied by minutes, always non-negative


@dataclass(frozen=True)
class ResponsibilityIntervalCharge:
    """One customer's charge for one left-closed/right-open minute slot."""
    customer: str
    minute: int
    end_minute: int
    duration: int
    baseline_shortage: int
    shortage: int
    increment: int  # shortage above the opening state, per slot unit
    shares: tuple[ResponsibilityShare, ...]

    @property
    def allocated(self):
        return sum(share.amount for share in self.shares)


@dataclass(frozen=True)
class ResponsibilitySheet:
    """Immutable signed responsibility bill for a [start_minute, end_minute) window."""
    sheet_id: str
    start_minute: int
    end_minute: int
    issued: int
    intervals: tuple[ResponsibilityIntervalCharge, ...]
    customer_totals: dict[str, int]
    owner_totals: dict[str, int]
    total: int

    def charge(self, customer, minute):
        for charge in self.intervals:
            if charge.customer == customer and charge.minute == minute:
                return charge
        raise ResponsibilityError(f'no interval charge for {customer!r} at minute {minute}')

    def intervals_for(self, customer):
        return tuple(charge for charge in self.intervals if charge.customer == customer)

    def share_of(self, owner):
        return self.owner_totals.get(owner, 0)


@dataclass(frozen=True)
class ResponsibilityDelta:
    owner: str
    origin: str
    amount: int  # recomputed current value minus the signed basis value (signed)


@dataclass(frozen=True)
class ResponsibilitySupplement:
    """Signed differential bill: current recomputation minus the signed sheet."""
    supplement_id: str
    basis_sheet_id: str
    start_minute: int
    end_minute: int
    issued: int
    correction_version: int
    recomputed: ResponsibilitySheet
    deltas: tuple[ResponsibilityDelta, ...]
    total_delta: int

    def delta_of(self, owner):
        for delta in self.deltas:
            if delta.owner == owner:
                return delta.amount
        return 0


class ResponsibilityAccount:
    """Append-only control history plus the fixed effect-order allocation rule.

    Fixed rule (no strategy switch): for every minute slot, replay history from
    the opening baseline; group the last-write-still-unavailable controls by
    attribution object; order groups by the submission sequence of the writes
    that established their current unavailability; then add groups in that
    order and book each customer's sequential marginal shortage increase. The
    earlier party that first truncated supply carries an overlap slot; a later
    party that does not deepen the gap starts carrying from the slot where it
    actually takes over the cutoff. Every share is non-negative and the shares
    of a slot sum exactly to that customer's incremental shortage, multiplied
    by the slot duration.
    """

    def __init__(self, network, baseline_state, start_minute):
        self.network = network
        self.baseline_state = baseline_state
        self.start_minute = require_account_minute(start_minute)
        self._entries = []
        self._corrections = {}
        self._correction_audit = []
        self._sheets = []
        self._supplements = []
        self._seq = 0
        self._sheet_seq = 0
        self._supplement_seq = 0
        self._correction_version = 0
        self._baseline_assessment = network.assess(baseline_state)

    @property
    def correction_version(self):
        return self._correction_version

    def record_write(self, *, minute, origin, owner, action, control_type, control, value):
        require_account_minute(minute)
        if origin not in (RESPONSIBILITY_ORIGIN_ORDER, RESPONSIBILITY_ORIGIN_EVENT):
            raise ResponsibilityError('unknown responsibility origin')
        if not isinstance(owner, str) or not owner:
            raise ResponsibilityError('responsibility owner (order or event id) is required')
        if control_type not in ('valve', 'zone'):
            raise ResponsibilityError('control type must be valve or zone')
        if control_type == 'valve' and control not in self.network.valves:
            raise ResponsibilityError(f'unknown valve {control!r}')
        if control_type == 'zone' and control not in self.network.zones:
            raise ResponsibilityError(f'unknown pressure zone {control!r}')
        self._seq += 1
        entry = _LedgerEntry(self._seq, f'R{self._seq}', minute, origin, owner,
                             action, control_type, control, value)
        self._entries.append(entry)
        return self._view(entry)

    def records(self):
        return tuple(self._view(entry) for entry in self._entries)

    def corrections(self):
        return tuple(self._correction_audit)

    def sheets(self):
        return tuple(self._sheets)

    def sheet(self, sheet_id):
        for sheet in self._sheets:
            if sheet.sheet_id == sheet_id:
                return sheet
        raise ResponsibilityError(f'unknown responsibility sheet {sheet_id!r}')

    def supplements(self):
        return tuple(self._supplements)

    def supplement(self, supplement_id):
        for supplement in self._supplements:
            if supplement.supplement_id == supplement_id:
                return supplement
        raise ResponsibilityError(f'unknown responsibility supplement {supplement_id!r}')

    def correct_record(self, record_ref, value, actor=None, *, observation_only=False):
        entry = self._resolve(record_ref)
        if observation_only and not (entry.origin == RESPONSIBILITY_ORIGIN_EVENT
                                     and entry.control_type == 'valve'
                                     and entry.action == 'observe'):
            raise ResponsibilityError('only a field valve observation record can be corrected')
        if entry.control_type == 'valve' and value is not None and type(value) is not bool:
            raise ValueError('valve position must be True, False or None')
        if entry.control_type == 'zone' and type(value) is not bool:
            raise ValueError('zone correction must be a boolean cut flag')
        previous = self._effective_value(entry)
        self._corrections[entry.record_id] = value
        self._correction_version += 1
        self._correction_audit.append(
            (entry.record_id, previous, value, actor, self._correction_version))
        return self._view(entry)

    def sign_sheet(self, start_minute, end_minute):
        self._check_range(start_minute, end_minute)
        self._sheet_seq += 1
        sheet = self._compute_sheet(start_minute, end_minute,
                                    sheet_id=f'SHEET-{self._sheet_seq:03d}',
                                    issued=self._sheet_seq)
        self._sheets.append(sheet)
        return sheet

    def issue_supplement(self):
        if not self._sheets:
            raise ResponsibilityError('sign an original responsibility sheet before a supplement')
        basis = self._sheets[-1]
        if self._supplements:
            last = self._supplements[-1]
            if (last.basis_sheet_id == basis.sheet_id
                    and last.correction_version == self._correction_version):
                # No new correction since the last supplement: never duplicate it.
                return last
        current = self._compute_sheet(basis.start_minute, basis.end_minute,
                                       sheet_id=f'{basis.sheet_id}@recomputed',
                                       issued=basis.issued)
        origins = {}
        for charge in (*basis.intervals, *current.intervals):
            for share in charge.shares:
                origins[share.owner] = share.origin
        owners = sorted(set(basis.owner_totals) | set(current.owner_totals))
        deltas = tuple(
            ResponsibilityDelta(owner, origins.get(owner, RESPONSIBILITY_ORIGIN_ORDER),
                                current.owner_totals.get(owner, 0)
                                - basis.owner_totals.get(owner, 0))
            for owner in owners
        )
        self._supplement_seq += 1
        supplement = ResponsibilitySupplement(
            f'SUPP-{self._supplement_seq:03d}', basis.sheet_id,
            basis.start_minute, basis.end_minute, self._supplement_seq,
            self._correction_version, current, deltas,
            sum(delta.amount for delta in deltas))
        self._supplements.append(supplement)
        return supplement

    def _check_range(self, start_minute, end_minute):
        require_account_minute(start_minute)
        require_account_minute(end_minute)
        if end_minute <= start_minute:
            raise ResponsibilityError('sheet window must be left-closed/right-open with end > start')
        if start_minute < self.start_minute:
            raise ResponsibilityError('sheet window starts before the account opening minute')

    def _resolve(self, record_ref):
        if isinstance(record_ref, ResponsibilityRecord):
            record_ref = record_ref.record_id
        if type(record_ref) is int and not isinstance(record_ref, bool):
            for entry in self._entries:
                if entry.seq == record_ref:
                    return entry
        if isinstance(record_ref, str):
            for entry in self._entries:
                if (entry.record_id == record_ref
                        or entry.record_id == f'R{record_ref}'
                        or record_ref == str(entry.seq)):
                    return entry
        raise ResponsibilityError(f'unknown responsibility record {record_ref!r}')

    def _effective_value(self, entry):
        return self._corrections.get(entry.record_id, entry.value)

    def _view(self, entry):
        effective = self._effective_value(entry)
        return ResponsibilityRecord(
            entry.record_id, entry.seq, entry.minute, entry.origin, entry.owner,
            entry.action, entry.control_type, entry.control, entry.value,
            effective, entry.record_id in self._corrections)

    def _compute_sheet(self, start_minute, end_minute, *, sheet_id, issued):
        charges = []
        customer_totals = defaultdict(int)
        owner_totals = defaultdict(int)
        for minute in range(start_minute, end_minute):
            slot_charges = self._compute_slot(minute)
            charges.extend(slot_charges)
            for charge in slot_charges:
                customer_totals[charge.customer] += charge.increment * charge.duration
                for share in charge.shares:
                    owner_totals[share.owner] += share.amount
        total = sum(customer_totals.values())
        if sum(owner_totals.values()) != total:
            raise ResponsibilityError('internal allocation mismatch: shares do not sum to the gap')
        return ResponsibilitySheet(sheet_id, start_minute, end_minute, issued,
                                   tuple(charges), dict(customer_totals),
                                   dict(owner_totals), total)

    def _compute_slot(self, minute):
        # Replay every successful write effective at or before this slot start,
        # in global submission order; the last write per control wins.
        positions = dict(self.baseline_state.valve_positions)
        cuts = set(self.baseline_state.cut_zones)
        winner = {}
        for entry in self._entries:
            if entry.minute > minute:
                continue
            value = self._effective_value(entry)
            if entry.control_type == 'valve':
                positions[entry.control] = value
            elif value:
                cuts.add(entry.control)
            else:
                cuts.discard(entry.control)
            winner[(entry.control_type, entry.control)] = (entry, value)

        actual_state = self.network.state(positions, cuts)
        assessed = self.network.assess(actual_state)
        baseline = self._baseline_assessment

        # Group the last-write-still-unavailable controls by attribution owner.
        groups = {}
        for (control_type, control), (entry, value) in winner.items():
            unavailable = value is not True if control_type == 'valve' else bool(value)
            if not unavailable:
                continue
            group = groups.setdefault(entry.owner, {
                'origin': entry.origin, 'seq_key': entry.seq, 'controls': []})
            group['seq_key'] = min(group['seq_key'], entry.seq)
            group['controls'].append((control_type, control, value))
        ordered_owners = sorted(groups, key=lambda owner: (groups[owner]['seq_key'], owner))

        slot_charges = []
        for customer in sorted(self.network.customers):
            baseline_shortage = baseline[customer].shortage
            actual_shortage = assessed[customer].shortage
            increment = actual_shortage - baseline_shortage
            if increment < 0:
                raise ResponsibilityError(
                    f'replayed state for {customer} cannot improve on the opening state')
            duration = 1  # integer-minute grid: [minute, minute + 1)
            current_positions = dict(self.baseline_state.valve_positions)
            current_cuts = set(self.baseline_state.cut_zones)
            previous_shortage = baseline_shortage
            shares = []
            for owner in ordered_owners:
                group = groups[owner]
                for control_type, control, value in group['controls']:
                    if control_type == 'valve':
                        current_positions[control] = value
                    elif value:
                        current_cuts.add(control)
                    else:
                        current_cuts.discard(control)
                hypothetical = self.network.state(current_positions, current_cuts)
                current_shortage = self.network.assess(hypothetical)[customer].shortage
                marginal = current_shortage - previous_shortage
                if marginal < 0:
                    raise ResponsibilityError('sequential marginal share must be non-negative')
                shares.append(ResponsibilityShare(owner, group['origin'], marginal * duration))
                previous_shortage = current_shortage
            if previous_shortage != actual_shortage:
                raise ResponsibilityError('sequential replay did not reach the actual slot state')
            slot_charges.append(ResponsibilityIntervalCharge(
                customer, minute, minute + duration, duration,
                baseline_shortage, actual_shortage, increment, tuple(shares)))
        return tuple(slot_charges)


# The accounting engine is also commonly referred to as the responsibility ledger.
ResponsibilityLedger = ResponsibilityAccount


@dataclass(frozen=True)
class _LedgerEntry:
    seq: int
    record_id: str
    minute: int
    origin: str
    owner: str
    action: str
    control_type: str
    control: str
    value: object


class Operations:
    def __init__(self, network, state, stocks=()):
        self.network = network
        self._state = network.state(state.valve_positions, state.cut_zones)
        self._orders = {}
        self._acceptances = {}
        self._reviews = []
        self._temporary = TemporarySupply(stocks, network.customers)
        self._lock = RLock()
        self._responsibility = None

    @property
    @synchronized
    def state(self):
        return self._state

    @synchronized
    def supply(self):
        return self.network.assess(self._state)

    @synchronized
    def order(self, order):
        return self._orders[order]

    @synchronized
    def acceptance(self, order, segment):
        return self._acceptances[order, segment]

    @synchronized
    def reviews(self, order):
        self.order(order)
        return tuple(r for r in self._reviews if r.acceptance.order == order)

    @synchronized
    def submit(self, order, *, valves=(), zones=(), segments=()):
        if not order or order in self._orders:
            raise ValueError("missing or duplicate order identifier")
        valves, zones, segments = map(frozenset, (valves, zones, segments))
        if valves - self.network.valves or zones - self.network.zones:
            raise ValueError("unknown isolation control")
        if segments - self.network.pipes.keys() or not (valves or zones):
            raise ValueError("unknown segment or missing isolation control")
        controlled = frozenset(p.id for p in self.network.pipes.values()
                               if p.valve in valves or p.zone in zones)
        segments |= controlled
        downstream = self.network.reachable(
            (self.network.pipes[s].outlet for s in segments), self.network.pipes.values())
        affected = frozenset(c.id for c in self.network.customers.values() if c.node in downstream)
        record = WorkOrder(order, valves, zones, segments, affected)
        self._orders[order] = record
        return record

    @synchronized
    def approve(self, order, approver):
        record = self._require(order, 'draft')
        self._actor(approver)
        self._check_conflicts(record)
        return self._save(record, status='approved', approver=approver)

    @synchronized
    def handoff(self, order, crew):
        record = self._require(order, 'approved')
        self._actor(crew)
        self._check_conflicts(record)
        return self._save(record, status='assigned', crew=crew)

    @synchronized
    def isolate(self, order, crew, minute=None):
        minute = self._account_minute(minute)
        record = self._require(order, 'assigned')
        if crew != record.crew:
            raise ValueError("construction crew does not hold this order")
        self._check_conflicts(record)
        projected = self._isolated_state(record.valves, record.zones)
        needs = self._check_temporary(record, projected)
        self._state = projected
        record = self._save(record, status='active', temporary_needs=tuple(sorted(needs.items())))
        for segment in sorted(record.segments):
            self._acceptances[order, segment] = Acceptance(order, segment)
        self._review('isolation', crew)
        if self._responsibility is not None:
            for valve in sorted(record.valves):
                self._responsibility.record_write(
                    minute=minute, origin=RESPONSIBILITY_ORIGIN_ORDER, owner=order,
                    action='isolate', control_type='valve', control=valve, value=False)
            for zone in sorted(record.zones):
                self._responsibility.record_write(
                    minute=minute, origin=RESPONSIBILITY_ORIGIN_ORDER, owner=order,
                    action='isolate', control_type='zone', control=zone, value=True)
        return record

    @synchronized
    def observe_valve(self, valve, position, actor, minute=None, event=None):
        """Record a field observation, including loss of valve telemetry (None).

        When responsibility accounting is open, ``minute`` is the explicit
        integer booking minute and ``event`` is the field event number used for
        attribution; every successful call becomes an independent history
        record even when the observed position is unchanged.
        """
        minute = self._account_minute(minute)
        event = self._account_event(event)
        return self._write_valve_position(
            valve, position, actor, minute,
            RESPONSIBILITY_ORIGIN_EVENT, event, 'observe')

    @synchronized
    def reopen_valve(self, order, valve, actor, minute=None):
        record = self._require(order, 'active')
        if valve not in record.valves:
            raise ValueError("valve is outside this order")
        minute = self._account_minute(minute)
        return self._write_valve_position(
            valve, True, actor, minute,
            RESPONSIBILITY_ORIGIN_ORDER, order, 'reopen')

    def _write_valve_position(self, valve, position, actor, minute, origin, owner, action):
        self._actor(actor)
        positions = dict(self._state.valve_positions)
        if valve not in positions:
            raise ValueError("unknown valve")
        changed = positions[valve] is not position
        positions[valve] = position
        self._state = self.network.state(positions, self._state.cut_zones)
        if changed:
            self._clear_valve_verification(valve)
        self._review(f'valve observed: {valve}={position}', actor)
        if self._responsibility is not None:
            return self._responsibility.record_write(
                minute=minute, origin=origin, owner=owner, action=action,
                control_type='valve', control=valve, value=position)
        return None

    @synchronized
    def reconnect_zone(self, order, zone, actor, minute=None):
        minute = self._account_minute(minute)
        record = self._require(order, 'active')
        self._actor(actor)
        if zone not in record.zones:
            raise ValueError("zone is outside this order")
        self._state = self.network.state(self._state.valve_positions, self._state.cut_zones - {zone})
        self._review(f'zone reconnected: {zone}', actor)
        if self._responsibility is not None:
            self._responsibility.record_write(
                minute=minute, origin=RESPONSIBILITY_ORIGIN_ORDER, owner=order,
                action='reconnect', control_type='zone', control=zone, value=False)
        return self.state

    @synchronized
    def verify_valve(self, order, segment, actor):
        record = self._segment(order, segment, actor)
        pipe = self.network.pipes[segment]
        if pipe.valve is not None and dict(self._state.valve_positions)[pipe.valve] is not True:
            raise ValueError("segment valve has no confirmed open position")
        return self._evidence(record, 'valve verification', actor, verified=actor)

    @synchronized
    def flush(self, order, segment, actor):
        record = self._segment(order, segment, actor)
        if not self._connected(self.network.pipes[segment], *self._connectivity()):
            raise ValueError("flushing requires a connected water source")
        return self._evidence(record, 'flushing', actor, flushed=actor, laboratory=None)

    @synchronized
    def report_lab(self, order, segment, actor, passed):
        record = self._segment(order, segment, actor)
        if type(passed) is not bool:
            raise ValueError("laboratory result must be pass or fail")
        if record.flushed is None:
            raise ValueError("laboratory sample requires current flushing evidence")
        return self._evidence(record, 'laboratory result', actor, laboratory=(actor, passed))

    @synchronized
    def invalidate(self, order, segment, actor, reason):
        record = self._segment(order, segment, actor)
        if not reason:
            raise ValueError("invalidation requires a reason")
        return self._invalidate(record, actor, reason)

    @synchronized
    def rework(self, order, segment, crew, reason, minute=None):
        minute = self._account_minute(minute)
        record = self._segment(order, segment, crew)
        job = self.order(order)
        if job.crew != crew or not reason:
            raise ValueError("rework requires the assigned crew and a reason")
        pipe = self.network.pipes[segment]
        if pipe.valve in job.valves:
            valves, zones = {pipe.valve}, set()
        elif pipe.zone in job.zones:
            valves, zones = set(), {pipe.zone}
        else:
            raise ValueError("segment has no local isolation control in this order")
        projected = self._isolated_state(valves, zones)
        needs = self._check_temporary(job, projected)
        self._state = projected
        self._save(job, temporary_needs=tuple(sorted(needs.items())))
        for candidate in sorted(job.segments):
            other = self.network.pipes[candidate]
            if candidate == segment or other.valve in valves or other.zone in zones:
                self._acceptances[order, candidate] = self._reset(self._acceptances[order, candidate])
        self._review(f'rework {record.segment}: {reason}', crew)
        if self._responsibility is not None:
            if pipe.valve in valves:
                self._responsibility.record_write(
                    minute=minute, origin=RESPONSIBILITY_ORIGIN_ORDER, owner=order,
                    action='rework', control_type='valve', control=pipe.valve, value=False)
            else:
                self._responsibility.record_write(
                    minute=minute, origin=RESPONSIBILITY_ORIGIN_ORDER, owner=order,
                    action='rework', control_type='zone', control=pipe.zone, value=True)
        return self.acceptance(order, segment)

    @synchronized
    def reserve(self, order, reservation, customer, source, amount):
        record = self._require(order, 'approved', 'assigned', 'active')
        if customer not in record.affected:
            raise ValueError("customer is outside this order's impact scope")
        return self._temporary.reserve(order, reservation, customer, source, amount)

    @synchronized
    def confirm(self, reservation):
        return self._temporary.confirm(reservation)

    @synchronized
    def dispatch(self, reservation, crew):
        return self._temporary.handoff(reservation, crew)

    @synchronized
    def deliver(self, reservation, crew, amount):
        return self._temporary.deliver(reservation, crew, amount)

    @synchronized
    def return_water(self, reservation, source, amount):
        return self._temporary.return_water(reservation, source, amount)

    @synchronized
    def backup_available(self, source):
        return self._temporary.available(source)

    @synchronized
    def reservations(self, order):
        self.order(order)
        return self._temporary.for_order(order)

    @synchronized
    def complete(self, order):
        record = self._require(order, 'active')
        if any(not self.acceptance(order, segment).restored for segment in record.segments):
            raise ValueError("all segments require acceptance")
        return self._save(record, status='completed')

    @synchronized
    def cancel(self, order):
        return self._save(self._require(order, 'draft', 'approved', 'assigned'), status='cancelled')

    @synchronized
    def settle_event(self):
        water, followups = [], []
        for job in self._orders.values():
            records = self.reservations(job.id)
            needs = dict(job.temporary_needs)
            reasons = []
            terminal = job.status in {'completed', 'cancelled'}
            if not terminal:
                reasons.append(f'work order status: {job.status}')
            for customer in sorted(needs.keys() | {r.customer for r in records}):
                lots = [r for r in records if r.customer == customer]
                row = Reconciliation(job.id, customer, needs.get(customer, 0),
                                     sum(r.delivered for r in lots), sum(r.returned for r in lots),
                                     sum(r.reserved - r.delivered - r.returned for r in lots))
                water.append(row)
                if row.shortfall:
                    reasons.append(f'{customer}: delivery shortfall {row.shortfall}')
                if row.outstanding:
                    reasons.append(f'{customer}: account for {row.outstanding} of backup water')
                if terminal:
                    for r in lots:
                        if r.reserved == r.delivered + r.returned:
                            self._temporary.settle(r.id)
            if reasons:
                followups.append(Followup(job.id, job.affected, tuple(reasons)))
        return Settlement(tuple(water), tuple(followups))

    # ------------------------------------------------------------------
    # 管网停水责任单：开账、历史查阅、签单、更正与补单
    # ------------------------------------------------------------------

    @property
    def responsibility_account(self):
        """The open ResponsibilityAccount, or None when bookkeeping is unused."""
        return self._responsibility

    @synchronized
    def open_responsibility_account(self, start_minute):
        """Open the responsibility ledger at ``start_minute``.

        Every valve of the drill network must currently be confirmed open
        (True) and every pressure zone connected; otherwise no account opens
        and no history is written.
        """
        if self._responsibility is not None:
            raise ResponsibilityError('responsibility account is already open')
        minute = require_account_minute(start_minute)
        positions = dict(self._state.valve_positions)
        unconfirmed = sorted(v for v in self.network.valves
                             if positions.get(v) is not True)
        if unconfirmed:
            raise ResponsibilityError(
                'all valves must be confirmed open at account opening: '
                + ', '.join(unconfirmed))
        if self._state.cut_zones:
            raise ResponsibilityError(
                'all pressure zones must be connected at account opening: '
                + ', '.join(sorted(self._state.cut_zones)))
        self._responsibility = ResponsibilityAccount(self.network, self._state, minute)
        return self._responsibility

    @synchronized
    def responsibility_records(self):
        if self._responsibility is None:
            return ()
        return self._responsibility.records()

    @synchronized
    def sign_responsibility_sheet(self, start_minute, end_minute):
        """Sign an immutable responsibility bill for [start_minute, end_minute)."""
        if self._responsibility is None:
            raise ResponsibilityError('open a responsibility account before signing a sheet')
        return self._responsibility.sign_sheet(start_minute, end_minute)

    @synchronized
    def responsibility_sheets(self):
        if self._responsibility is None:
            return ()
        return self._responsibility.sheets()

    @synchronized
    def responsibility_sheet(self, sheet_id):
        if self._responsibility is None:
            raise ResponsibilityError('responsibility account is not open')
        return self._responsibility.sheet(sheet_id)

    @synchronized
    def correct_responsibility_record(self, record, position, actor=None):
        """Correct the historical effect of one record by its record number.

        The overlay changes only that record's replay value; later records
        (such as a repeated verification) and work-order actions are untouched,
        and the live valve/zone state is never modified.
        """
        if self._responsibility is None:
            raise ResponsibilityError('responsibility account is not open')
        return self._responsibility.correct_record(record, position, actor)

    @synchronized
    def correct_observation(self, record, position, actor=None):
        """Correct one field valve observation record (the typical correction)."""
        if self._responsibility is None:
            raise ResponsibilityError('responsibility account is not open')
        return self._responsibility.correct_record(
            record, position, actor, observation_only=True)

    @synchronized
    def issue_responsibility_supplement(self):
        """Issue the signed differential bill against the latest signed sheet.

        Re-issuing with no new correction returns the same supplement, so the
        same difference is never booked twice.
        """
        if self._responsibility is None:
            raise ResponsibilityError('responsibility account is not open')
        return self._responsibility.issue_supplement()

    @synchronized
    def responsibility_supplements(self):
        if self._responsibility is None:
            return ()
        return self._responsibility.supplements()

    @synchronized
    def responsibility_supplement(self, supplement_id):
        if self._responsibility is None:
            raise ResponsibilityError('responsibility account is not open')
        return self._responsibility.supplement(supplement_id)

    # Readable aliases for the duty-desk vocabulary.
    open_account = open_responsibility_account
    open_ledger = open_responsibility_account
    start_responsibility = open_responsibility_account
    sign_sheet = sign_responsibility_sheet
    issue_responsibility_sheet = sign_responsibility_sheet
    issue_sheet = sign_responsibility_sheet
    sign_responsibility = sign_responsibility_sheet
    responsibility_history = responsibility_records
    ledger_records = responsibility_records
    list_records = responsibility_records
    correct_record = correct_responsibility_record
    issue_supplement = issue_responsibility_supplement
    supplement = issue_responsibility_supplement
    sign_supplement = issue_responsibility_supplement
    issue_responsibility_supplement_sheet = issue_responsibility_supplement

    def _account_minute(self, minute):
        if self._responsibility is None:
            return minute
        return require_account_minute(minute)

    def _account_event(self, event):
        if self._responsibility is None:
            return event
        if not isinstance(event, str) or not event.strip():
            raise ResponsibilityError(
                'a field observation booked to a responsibility account must note its event number')
        return event

    def _check_conflicts(self, job):
        conflicts = [other.id for other in self._orders.values()
                     if other.id != job.id and other.status == 'active'
                     and (job.segments & other.segments or job.affected & other.affected
                          or job.valves & other.valves or job.zones & other.zones)]
        if conflicts:
            raise Conflict(conflicts)

    def _check_temporary(self, job, projected):
        current = self.supply()
        needs = dict(job.temporary_needs)
        missing = {}
        for customer, supply in self.network.assess(projected).items():
            if not self.network.customers[customer].critical or supply.shortage <= current[customer].shortage:
                continue
            additional = supply.shortage if job.status == 'assigned' else (
                supply.shortage - current[customer].shortage
            )
            amount = needs.get(customer, 0) + additional
            needs[customer] = amount
            covered = sum(r.reserved - r.returned for r in self.reservations(job.id)
                          if r.customer == customer and r.confirmed and not r.settled)
            if covered < amount:
                missing[customer] = amount - covered
        if missing:
            raise UnconfirmedSupply(missing)
        return needs

    def _isolated_state(self, valves, zones):
        positions = dict(self._state.valve_positions)
        positions.update(dict.fromkeys(valves, False))
        return self.network.state(positions, self._state.cut_zones | zones)

    def _require(self, order, *statuses):
        record = self.order(order)
        if record.status not in statuses:
            raise ValueError(f'order {order} has status {record.status}, expected {statuses}')
        return record

    def _save(self, record, **changes):
        updated = replace(record, **changes)
        self._orders[record.id] = updated
        return updated

    @staticmethod
    def _actor(actor):
        if not actor:
            raise ValueError('actor is required')

    def _segment(self, order, segment, actor):
        self._require(order, 'active')
        self._actor(actor)
        return self.acceptance(order, segment)

    def _evidence(self, record, action, actor, **updates):
        self._acceptances[record.order, record.segment] = replace(record, **updates)
        self._review(action, actor)
        return self.acceptance(record.order, record.segment)

    @staticmethod
    def _reset(record):
        return replace(record, revision=record.revision + 1, verified=None, flushed=None, laboratory=None)

    def _invalidate(self, record, actor, reason):
        self._acceptances[record.order, record.segment] = self._reset(record)
        self._review(f'invalidation {record.segment}: {reason}', actor)
        return self.acceptance(record.order, record.segment)

    def _clear_valve_verification(self, valve):
        for key, record in self._acceptances.items():
            if self.order(record.order).status == 'active' and self.network.pipes[record.segment].valve == valve:
                self._acceptances[key] = replace(record, verified=None)

    def _connectivity(self):
        pipes = self.network.open_pipes(self._state)
        reached = self.network.reachable((s.node for s in self.network.sources.values()), pipes)
        return {p.id for p in pipes}, reached

    @staticmethod
    def _connected(pipe, open_segments, reached):
        return pipe.id in open_segments and pipe.inlet in reached

    def _review(self, action, actor):
        connectivity = self._connectivity()
        positions = dict(self._state.valve_positions)
        for key, record in self._acceptances.items():
            if self.order(record.order).status != 'active':
                continue
            pipe = self.network.pipes[record.segment]
            reasons = []
            if pipe.zone in self._state.cut_zones:
                reasons.append('pressure zone isolated')
            if pipe.valve is not None:
                if positions[pipe.valve] is None:
                    reasons.append('valve position unknown')
                elif positions[pipe.valve] is False:
                    reasons.append('valve closed')
            if pipe.inlet not in connectivity[1]:
                reasons.append('no connected source at segment inlet')
            if record.verified is None:
                reasons.append('valve verification missing')
            if record.flushed is None:
                reasons.append('flushing evidence missing')
            if record.laboratory is None:
                reasons.append('laboratory result missing')
            elif not record.laboratory[1]:
                reasons.append('laboratory result failed')
            updated = replace(record, restored=not reasons, reasons=tuple(reasons) or ('accepted',))
            self._acceptances[key] = updated
            self._reviews.append(Review(action, actor, updated))
