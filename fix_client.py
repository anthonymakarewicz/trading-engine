import json
import logging
from datetime import datetime, timezone
from pathlib import Path

from fix_codec import decode, encode, fix_time, valid_time
from fix_transport import Transport, append_record, journal_records


def utc_now():
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def age(timestamp):
    return (datetime.now(timezone.utc) - datetime.fromisoformat(timestamp)).total_seconds()


class FixClient:
    """Construct under the session lock. One journal holds sent and handled messages."""

    def __init__(self, root, name, state, transport):
        self.root = Path(root)
        self.name = name
        self.transport = transport
        self.journal = Path(state) / "fix_session.jsonl"
        self.orders = {}
        self.aliases = {}
        self.sent = {}
        self.pending = {}
        self.exec_ids = set()
        self.next_answer = 1
        self.warned = set()
        for entry in journal_records(self.journal):
            self.apply(entry)
        if self.sent:
            number = len(self.sent)
            self.transport.publish_request(number, self.sent[number]["raw"])

    def quote(self, symbol):
        path = self.root / "marketdata" / (symbol + ".json")
        return json.loads(path.read_bytes())

    def request(self, kind, fields):
        timestamp = utc_now()
        number = len(self.sent) + 1
        raw = encode(kind, self.name, "EXCH", number, fix_time(timestamp),
                     [*fields, (60, fix_time(timestamp))])
        entry = dict(direction="sent", time=timestamp, fix=raw.decode("latin1"))
        append_record(self.journal, entry)
        self.apply(entry)
        self.transport.publish_request(number, raw)

    def new(self, client_id, symbol, side, quantity, price=None):
        fields = [(11, client_id), (55, symbol), (54, side), (38, quantity)]
        if price is None:
            fields.extend([(40, 1), (59, 3)])
        else:
            fields.extend([(40, 2), (44, price), (59, 0)])
        self.request("D", fields)

    def change(self, order, price=None):
        if order["pending"] or order["finished"]:
            return
        client_id = f"{self.name}-{len(self.sent) + 1}"
        fields = [(41, order["current"]), (11, client_id),
                  (55, order["symbol"]), (54, order["side"])]
        if price is None:
            self.request("F", fields)
        else:
            self.request("G", fields + [(38, order["qty"]), (40, 2), (44, price)])

    def poll(self):
        for number, raw in self.transport.answers(self.next_answer):
            seq, fields = decode(raw)
            msg = dict(fields)
            if (seq != self.next_answer or seq != number or len(fields) != len(msg)
                    or msg.get("49") != "EXCH" or msg.get("56") != self.name
                    or msg["35"] not in ("3", "8", "9") or not valid_time(msg.get("52", ""))):
                raise ValueError(f"Invalid exchange message {number} for {self.name}")
            entry = dict(direction="received", time=utc_now(), fix=raw.decode("latin1"))
            self.apply(entry)
            append_record(self.journal, entry)

    def check_timeouts(self, seconds):
        for number, order in self.pending.items():
            if number not in self.warned and age(self.sent[number]["time"]) >= seconds:
                logging.error("No answer to %s request %s", self.name, number)
                self.warned.add(number)

    def apply(self, entry):
        raw = entry["fix"].encode("latin1")
        number, fields = decode(raw)
        msg = dict(fields)
        kind = msg["35"]
        if entry["direction"] == "sent":
            client_id = msg["11"]
            if kind == "D":
                order = dict(root=client_id, current=client_id, symbol=msg["55"],
                             side=msg["54"], qty=int(msg["38"]), price=msg.get("44"),
                             created=entry["time"], acknowledged=None, finished=False,
                             reports=[])
                self.orders[client_id] = order
            else:
                order = self.aliases[msg["41"]]
            self.aliases[client_id] = order
            order["pending"] = number
            self.pending[number] = order
            self.sent[number] = dict(raw=raw, time=entry["time"], kind=kind)
            return
        self.next_answer += 1
        if kind == "8":
            if msg["17"] in self.exec_ids:
                return
            self.exec_ids.add(msg["17"])
        if kind == "3":
            request_number = int(msg["45"])
            order = self.pending[request_number]
        else:
            order = self.aliases[msg["11"]]
        order["reports"].append(msg)
        event = msg.get("150")
        direct_answer = kind in ("3", "9") or event in ("0", "5", "8") or (
            event == "4" and "41" in msg)
        if direct_answer:
            pending = order["pending"]
            self.pending.pop(pending)
            order["pending"] = None
            if kind == "3" and self.sent[pending]["kind"] == "D":
                order["finished"] = True
        if kind == "3" or event == "8" or (kind == "9" and msg["58"] != "already_finished"):
            logging.error("Rejected request for %s: %s", order["root"], msg["58"])
        elif kind == "9":
            logging.info("Order finished before change: %s", order["root"])
        if event in ("0", "5"):
            order.update(current=msg["11"], price=msg.get("44"), acknowledged=entry["time"])
        if kind == "8" and msg["39"] in ("2", "4", "8"):
            order["finished"] = True

