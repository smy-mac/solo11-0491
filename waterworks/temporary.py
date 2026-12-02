"""Backup stock, dispatch handoffs, and water reconciliation."""

from dataclasses import dataclass, replace

from .network import quantity


@dataclass(frozen=True)
class BackupStock:
    source: str
    quantity: int


@dataclass(frozen=True)
class Reservation:
    id: str
    order: str
    customer: str
    source: str
    reserved: int
    confirmed: bool = False
    handed_to: str | None = None
    delivered: int = 0
    returned: int = 0
    settled: bool = False


class TemporarySupply:
    def __init__(self, stocks, customers):
        self._stock = {}
        self._customers = customers
        self._reservations = {}
        for stock in stocks:
            if not stock.source or stock.source in self._stock:
                raise ValueError("missing or duplicate backup source")
            self._stock[stock.source] = quantity(stock.quantity)

    def available(self, source):
        return self._stock[source]

    def for_order(self, order):
        return tuple(r for r in self._reservations.values() if r.order == order)

    def reserve(self, order, reservation, customer, source, amount):
        quantity(amount, 1)
        if not reservation or reservation in self._reservations:
            raise ValueError("missing or duplicate reservation identifier")
        if source not in self._customers[customer].permitted_sources:
            raise ValueError("backup source is not permitted for this customer")
        if source not in self._stock or self._stock[source] < amount:
            raise ValueError("insufficient backup stock")
        record = Reservation(reservation, order, customer, source, amount)
        self._stock[source] -= amount
        self._reservations[reservation] = record
        return record

    def confirm(self, reservation):
        record = self._reservations[reservation]
        if record.settled or record.returned == record.reserved:
            raise ValueError("reservation no longer holds backup water")
        return self._save(record, confirmed=True)

    def handoff(self, reservation, crew):
        record = self._reservations[reservation]
        if not record.confirmed or record.handed_to is not None or record.settled or record.returned == record.reserved or not crew:
            raise ValueError("handoff requires a confirmed, undispatched reservation and a crew")
        return self._save(record, handed_to=crew)

    def deliver(self, reservation, crew, amount):
        record = self._reservations[reservation]
        quantity(amount, 1)
        if record.settled or not crew or crew != record.handed_to:
            raise ValueError("delivery requires the crew holding the reservation")
        if amount > record.reserved - record.delivered - record.returned:
            raise ValueError("delivery exceeds water remaining with the crew")
        return self._save(record, delivered=record.delivered + amount)

    def return_water(self, reservation, source, amount):
        record = self._reservations[reservation]
        quantity(amount, 1)
        if record.settled or source != record.source:
            raise ValueError("return water to its original permitted stock")
        if amount > record.reserved - record.delivered - record.returned:
            raise ValueError("return exceeds unused water")
        self._stock[source] += amount
        return self._save(record, returned=record.returned + amount)

    def settle(self, reservation):
        record = self._reservations[reservation]
        if record.delivered + record.returned != record.reserved:
            raise ValueError("reservation still has water to account for")
        return self._save(record, settled=True)

    def _save(self, record, **changes):
        updated = replace(record, **changes)
        self._reservations[record.id] = updated
        return updated
