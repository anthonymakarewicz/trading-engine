import argparse
import json
import logging
import time
from pathlib import Path

import trader_simplified_multi as trader
from fix_client import FixClient, age
from fix_transport import Transport, write_atomic


def finish_reservation(receipt):
    """Finish the three local writes if the trader stopped while reserving a slice."""
    saved = json.loads(receipt.read_bytes())
    seq = saved["seq"]
    decision_path = trader.DECISIONS_DIR / f"order_{seq:012d}.json"
    if decision_path.exists():
        decision = trader.read_json(decision_path)
        symbol = decision["instrument"]
        allocation = decision["allocation"]
        signed = sum(allocation.values())
        header = f"{decision['created_at']},{symbol},{signed},{seq},{json.dumps(allocation)}\n"
        write_atomic(trader.FIX_ORDER_DIR / f"{seq}.{symbol}.new.txt", header.encode())
        remaining = {name: lots - allocation[name] for name, lots in saved["before"].items()}
        desired = trader.FIX_ORDER_DIR / f"trade.{symbol}.{sum(remaining.values())}"
        write_atomic(desired, json.dumps(remaining).encode())
        previous = trader.FIX_ORDER_DIR / saved["filename"]
        if previous != desired:
            previous.unlink(missing_ok=True)
    receipt.unlink()


def reserve_slice(decisions, desired, receipt):
    symbol = desired.name.split(".")[1]
    if int(desired.name.split(".")[-1]) == 0:
        return None
    seq = max((order["order_seq"] for order in decisions), default=0) + 1
    saved = dict(seq=seq, filename=desired.name, before=trader.read_json(desired))
    write_atomic(receipt, json.dumps(saved).encode())
    path = trader.record_new_order_decision(decisions, symbol)
    receipt.unlink()
    return path


def reports_for_booking(decision, reports):
    remaining = decision["allocation"].copy()
    rows = []
    for report in reports:
        row = {"fix": report}
        if report.get("150") == "F":
            quantity = int(report["32"])
            allocation = trader.split_allocation(remaining, quantity)
            for investor, lots in allocation.items():
                remaining[investor] -= lots
            row.update(execution_id=report["17"], order_client_id=decision["order_client_id"],
                       instrument=decision["instrument"], side=decision["side"],
                       quantity=quantity, price=report["31"], allocation=allocation,
                       cumulative_quantity=int(report["14"]), leaves_quantity=int(report["151"]),
                       status="filled" if report["39"] == "2" else "partially_filled")
        rows.append(row)
    booked = {name: lots - remaining[name] for name, lots in decision["allocation"].items()}
    return rows, booked


def update_work_file(path, decision, order):
    rows, booked = reports_for_booking(decision, order["reports"])
    # The signal already reads the signed allocation from this header.
    allocation = booked if order["finished"] else decision["allocation"]
    header = (f"{decision['created_at']},{decision['instrument']},{sum(allocation.values())},"
              f"{decision['order_seq']},{json.dumps(allocation)}\n")
    content = header + "".join(json.dumps(row) + "\n" for row in rows)
    data = content.encode()
    if path.read_bytes() != data:
        write_atomic(path, data)
    if order["finished"]:
        path.rename(trader.FILLED_DIR / path.name)


def handle_order(path, client, repeg_seconds):
    decision_path, decision = trader.get_recorded_order(path)
    client_id = decision["order_client_id"]
    order = client.orders.get(client_id)
    if order and order["reports"]:
        update_work_file(path, decision, order)
        if order["finished"]:
            return
    quote = client.quote(decision["instrument"])
    if quote["bid"] is None or quote["ask"] is None:
        return
    side = "1" if decision["side"] == "BUY" else "2"
    price = quote["ask"] if side == "1" else quote["bid"]
    if order is None:
        if path.name.endswith(".new.txt"):
            decision["quote"] = quote
            decision["timestamp"] = trader.get_current_utc_timestamp()
            trader.write_json(decision_path, decision)
            path.rename(path.with_name(path.name.removesuffix(".new.txt") + ".work.txt"))
        client.new(client_id, decision["instrument"], side, decision["quantity"], price)
    elif not order["pending"] and age(order["acknowledged"]) >= repeg_seconds:
        if price != order["price"]:
            client.change(order, price)


def run(root, name, repeg_seconds, timeout):
    transport = Transport(root, name)
    for folder in (trader.NEW_ORDER_DIR, trader.FIX_ORDER_DIR, trader.FILLED_DIR, trader.DECISIONS_DIR):
        folder.mkdir(parents=True, exist_ok=True)
    with transport.lock_client():
        receipt = trader.DATA_DIR / ".reserving.json"
        if receipt.exists():
            finish_reservation(receipt)
        client = FixClient(root, name, trader.DATA_DIR, transport)
        try:
            next_decision = 0
            while True:
                client.poll()
                for path in sorted(trader.FIX_ORDER_DIR.glob("*.work.txt")):
                    handle_order(path, client, repeg_seconds)
                if time.monotonic() >= next_decision:
                    trader.record_and_select_new_trades()
                    decisions = trader.read_json_records(trader.DECISIONS_DIR)
                    for desired in sorted(trader.FIX_ORDER_DIR.glob("trade.*.*")):
                        symbol = desired.name.split(".")[1]
                        path = trader.get_active_order_path(symbol)
                        if path is None:
                            path = reserve_slice(decisions, desired, receipt)
                        if path and path.name.endswith(".new.txt"):
                            handle_order(path, client, repeg_seconds)
                    next_decision = time.monotonic() + trader.TIME_CYCLE
                client.check_timeouts(timeout)
                time.sleep(.05)
        except KeyboardInterrupt:
            while client.pending:
                client.poll()
                time.sleep(.02)
            for path in trader.FIX_ORDER_DIR.glob("*.work.txt"):
                _, decision = trader.get_recorded_order(path)
                order = client.orders.get(decision["order_client_id"])
                if order:
                    update_work_file(path, decision, order)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("exchange", type=Path)
    parser.add_argument("session")
    parser.add_argument("--repeg", type=float, default=5)
    parser.add_argument("--timeout", type=float, default=10)
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    run(args.exchange, args.session, args.repeg, args.timeout)

