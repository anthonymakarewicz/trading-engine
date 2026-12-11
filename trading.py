"""Sequence incoming FIX messages per session and publish replies and market data."""

from collections import defaultdict

from fix_codec import decode, encode, fix_time, validate
from fix_middle import Middle


class Exchange:
    """Hold one shared market and independent incoming and outgoing counters for each session."""
    def __init__(self, config):
        self.middle = Middle(config["instruments"])
        self.expected = {name: 1 for name in config["sessions"]}
        self.waiting = {name: {} for name in self.expected}
        self.next_out = defaultdict(lambda: 1)

    def send(self, session, kind, fields, time):
        number = self.next_out[session]
        raw = encode(kind, "EXCH", session, number, fix_time(time), fields)
        self.next_out[session] += 1
        return dict(session=session, fix=raw.decode("latin1").replace("\x01", "|"))

    def receive(self, record):
        """Process one replay record and return its FIX replies, session events and market updates."""
        name, time = record["session"], record["time"]
        try:
            number, fields = decode(record["fix"].replace("|", "\x01").encode("latin1"))
        except ValueError:
            return [dict(session=name, event="garbled")]

        pending = self.waiting[name]
        if number < self.expected[name] or number in pending:
            return [dict(session=name, event="duplicate")]

        pending[number] = fields
        if number > self.expected[name]:
            return [dict(session=name, event="gap")]

        before = {s: data.copy() for s, data in self.middle.market.items()}
        outputs = []

        # Once a gap closes, all released requests use the time of this incoming record.
        while self.expected[name] in pending:
            number = self.expected[name]
            fields = pending.pop(number)

            # An in-sequence message consumes its number even if validation rejects it.
            self.expected[name] += 1

            error = validate(fields, name)
            request = dict(fields)

            if error:
                tag, code, reason = error
                reply = [(45, number)]
                if tag:
                    reply.append((371, tag))
                if fields[2][1]:
                    reply.append((372, fields[2][1]))
                reply.extend([(373, code), (58, reason)])
                outputs.append(self.send(name, "3", reply, time))
                continue

            for recipient, kind, reply in self.middle.process(request, time):
                outputs.append(self.send(recipient, kind, reply, time))
            if request["55"] in before:
                self.middle.refresh_book(request["55"])

        # Publish one final market snapshot per changed instrument for the whole batch.
        for symbol, data in self.middle.market.items():
            if before[symbol] != data:
                data.update(seq=data["seq"] + 1, time=time)
                outputs.append(dict(marketdata=data.copy()))

        return outputs