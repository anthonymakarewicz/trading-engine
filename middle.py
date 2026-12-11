"""Apply exchange order rules and turn matching engine results into FIX reports."""

from collections import defaultdict
from decimal import Decimal
from fractions import Fraction

from fix_codec import fix_time, price_text
from matching_engine_part2 import MatchingEngine


def ticks_as_text(count, tick):
    """Convert integer ticks to an exact decimal price using the tick size of the instrument."""
    digits = tick.as_tuple()
    coefficient = int("".join(map(str, digits.digits))) * count
    return price_text(f"{coefficient}e{digits.exponent}")


def status(order):
    """Translate the current order state to its FIX OrdStatus (tag 39)."""
    if order["status"] == "filled":
        return "2"
    if order["status"] == "cancelled":
        return "4"
    return "1" if order["filled"] else "0"


class Middle:
    """Track client order IDs, execution values and market data across requests."""
    def __init__(self, instruments):
        self.ticks = {item["symbol"]: Decimal(item["tick"]) for item in instruments}
        if any(tick <= 0 for tick in self.ticks.values()):
            raise ValueError("Tick sizes must be positive")

        self.engine = MatchingEngine(list(self.ticks))

        self.used_ids = set()
        self.order_ids = {}
        self.orders = {}
        self.next_exec_id = 1
        self.traded_value = defaultdict(Fraction)

        self.market = {
            symbol: dict(symbol=symbol, seq=0, time=None, bid=None, bid_qty=0,
                         ask=None, ask_qty=0, last=None, last_qty=0, volume=0)
            for symbol in self.ticks
        }

    def check_request(self, request, order):
        """Return the first business rejection, consuming the client ID once the request reaches the middle."""
        kind = request["35"]
        symbol = request["55"]
        key = request["49"], request["11"]
        if key in self.used_ids:
            return "duplicate_order", 6

        # A business rejection still consumes this client ID for this session.
        self.used_ids.add(key)

        if kind == "D":
            if symbol not in self.ticks:
                return "unknown_instrument", 1
        elif order is None:
            return "unknown_order", 1
        elif symbol != order["instrument"] or request["54"] != order["side_code"]:
            return "bad_field", 99

        if kind in ("D", "G"):
            market = request["40"] == "1"
            if int(request["38"]) < 1:
                return "bad_field", 99
            if market and (kind == "G" or "44" in request or request["59"] != "3"):
                return "bad_field", 99
            if not market:
                if "44" not in request:
                    return "bad_field", 99
                ticks = Fraction(request["44"]) / Fraction(self.ticks[symbol])
                if ticks.denominator != 1:
                    return "bad_price", 99

        if order:
            if status(order) in ("2", "4"):
                return "already_finished", 0
            if kind == "G" and int(request["38"]) <= order["filled"]:
                return "too_small", 99

    def execution_report(self, order, event, state, filled, left, time,
                         request=None, trade=None, reason=None, reject_code=None):
        """Build a report showing the order immediately after a single event."""
        order_id = order["order_id"]
        fields = [(37, order_id), (11, request["11"] if request else order["client_order_id"])]
        if request and request["35"] in ("F", "G"):
            fields.append((41, request["41"]))
        fields.extend([(17, self.next_exec_id), (150, event), (39, state),
                       (55, order["instrument"]), (54, order["side_code"]),
                       (38, order["qty"]), (40, order["type_code"])])
        self.next_exec_id += 1
        if order["price_text"] is not None:
            fields.append((44, order["price_text"]))
        fields.append((59, order["tif_code"]))
        if trade:
            fields.extend([(32, trade[0]), (31, trade[1])])

        average = "0"
        if filled:
            # Round the exact volume-weighted average once, to six decimal places (half to even).
            micro_price = round(self.traded_value[order_id] * 1000000 / filled)
            average = price_text(f"{micro_price}e-6")
        fields.extend([(151, left), (14, filled), (6, average), (60, fix_time(time))])
        if reject_code is not None:
            fields.append((103, reject_code))
        if reason:
            fields.append((58, reason))
        return order["owner"], "8", fields

    def process(self, request, time):
        """Handle a new order (D), cancellation (F) or replacement (G) and return reports in delivery order."""
        owner, client_id = request["49"], request["11"]
        kind, symbol = request["35"], request["55"]
        original_id = self.order_ids.get((owner, request.get("41")))
        old = self.orders.get(original_id) if kind != "D" else None
        failure = self.check_request(request, old)

        if kind == "D":
            order = dict(order_id="NONE", client_order_id=client_id, owner=owner,
                         instrument=symbol, side_code=request["54"], qty=int(request["38"]),
                         type_code=request["40"], tif_code=request["59"],
                         price_text=price_text(request["44"]) if "44" in request else None)

        if failure:
            reason, code = failure
            if kind == "D":
                return [self.execution_report(order, "8", "8", 0, 0, time,
                                              reason=reason, reject_code=code)]
            known = old if reason not in ("duplicate_order", "unknown_order") else None
            return [(owner, "9", [(37, known["order_id"] if known else "NONE"),
                                  (11, client_id), (41, request["41"]),
                                  (39, status(known) if known else "8"),
                                  (434, 1 if kind == "F" else 2), (102, code), (58, reason)])]

        price = {}
        if "44" in request and kind in ("D", "G"):
            price["price"] = int(Fraction(request["44"]) / Fraction(self.ticks[symbol]))

        previous_filled = old["filled"] if old else 0

        if kind == "D":
            result = self.engine.add(owner=owner, client_order_id=client_id, instrument=symbol,
                                     side="buy" if request["54"] == "1" else "sell",
                                     type="limit" if request["40"] == "2" else "market",
                                     tif="day" if request["59"] == "0" else "ioc",
                                     qty=order["qty"], time=time, **price)
        elif kind == "F":
            order = old
            result = self.engine.cancel(owner=owner, order_id=original_id, time=time)
        else:
            order = old
            result = self.engine.amend(owner=owner, order_id=original_id,
                                       client_order_id=client_id, qty=int(request["38"]),
                                       time=time, **price)

        if result["result"] != "ok":
            raise ValueError(f"Unexpected engine rejection: {result}")

        order.update(result["order"])
        if kind == "G":
            order["price_text"] = price_text(request["44"])
        order_id = order["order_id"]
        self.orders[order_id] = order

        # Keep older aliases: a future cancel or replace may name any accepted ID for this order.
        self.order_ids[owner, client_id] = order_id
        if kind == "F":
            return [self.execution_report(order, "4", "4", previous_filled, 0, time, request)]

        # Acknowledge the request before reporting any fills it caused.
        reports = [self.execution_report(order, "0" if kind == "D" else "5",
                                         "1" if previous_filled else "0", previous_filled,
                                         order["qty"] - previous_filled, time, request)]

        for trade in result["executions"]:
            px = ticks_as_text(trade["price"], self.ticks[symbol])
            qty = trade["qty"]
            market = self.market[symbol]
            market.update(last=px, last_qty=qty, volume=market["volume"] + qty)

            # Each fill is reported to the incoming owner first and the resting owner second.
            first = trade["aggressor"]
            for side in (first, "sell" if first == "buy" else "buy"):
                snapshot = trade[side]
                resting = self.orders[snapshot["order_id"]]
                self.traded_value[snapshot["order_id"]] += Fraction(px) * qty
                filled, left = snapshot["filled"], snapshot["left"]
                if resting is not order:
                    resting.update(filled=filled, left=left, status="resting" if left else "filled")
                reports.append(self.execution_report(resting, "F", "1" if left else "2",
                                                     filled, left, time, trade=(qty, px)))

        # The protocol places self-match cancellations after all fill reports.
        for cancelled in result["cancelled"]:
            resting = self.orders[cancelled["order_id"]]
            resting.update(cancelled)
            reports.append(self.execution_report(resting, "4", "4", resting["filled"], 0,
                                                 time, reason="self_match"))

        if order["status"] == "cancelled":
            reports.append(self.execution_report(order, "4", "4", order["filled"], 0,
                                                 time, reason=order["cancel_reason"]))

        return reports

    def refresh_book(self, symbol):
        book = self.engine.book(symbol, 1)
        for side in ("bid", "ask"):
            levels = book[side + "s"]
            level = levels[0] if levels else None
            self.market[symbol][side] = ticks_as_text(level["price"], self.ticks[symbol]) if level else None
            self.market[symbol][side + "_qty"] = level["qty"] if level else 0