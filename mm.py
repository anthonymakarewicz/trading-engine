import json
import logging
import random
import sys
import time
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path

from fix_client import FixClient, age
from fix_middle import ticks_as_text
from fix_transport import Transport


def step(client, item, settings, rng):
    symbol = item["symbol"]
    orders = [order for order in client.orders.values()
              if order["symbol"] == symbol and not order["finished"]]
    available = [order for order in orders if not order["pending"]]
    if available and age(available[0]["created"]) > settings.get("L", 30):
        client.change(available[0])
        return
    if rng.random() >= settings.get("act_probability", .3):
        return
    action = rng.random()
    market = settings.get("market_probability", .05)
    cancel = market + settings.get("cancel_probability", .1)
    replace = cancel + settings.get("replace_probability", .1)
    if market <= action < replace:
        if not available:
            return
        order = rng.choice(available)
        if action < cancel:
            client.change(order)
            return
        side = order["side"]
    else:
        counted = [order for order in orders if not order["pending"]
                   or client.sent[order["pending"]]["kind"] == "D"]
        if len(counted) >= settings.get("M", 4):
            if available:
                client.change(available[0])
            return
        side = rng.choice(("1", "2"))
    tick = Decimal(item["tick"])
    quote = client.quote(symbol)
    if quote["last"] is not None:
        reference = Decimal(quote["last"])
    elif quote["bid"] is not None and quote["ask"] is not None:
        reference = (Decimal(quote["bid"]) + Decimal(quote["ask"])) / 2
    else:
        reference = Decimal(item["start"])
    reference_ticks = int((reference / tick).to_integral_value(rounding="ROUND_FLOOR"))
    offset = rng.randint(-1, settings.get("S", 5))
    price = ticks_as_text(reference_ticks + (offset if side == "2" else -offset), tick)
    if cancel <= action < replace:
        client.change(order, price)
    else:
        client.new(f"{client.name}-{len(client.sent)+1}", symbol, side,
                   rng.randint(1, settings.get("N", 5)), None if action < market else price)


def run(root, state, settings):
    rng = random.Random(settings["seed"])
    clients = []
    with ExitStack() as locks:
        for name in settings["sessions"]:
            transport = Transport(root, name)
            locks.enter_context(transport.lock_client())
            clients.append(FixClient(root, name, state / name, transport))
        try:
            while True:
                rng.shuffle(clients)
                for client in clients:
                    client.poll()
                    client.check_timeouts(settings.get("T", 10))
                    step(client, rng.choice(settings["instruments"]), settings, rng)
                time.sleep(settings.get("interval", .1))
        except KeyboardInterrupt:
            while any(client.pending for client in clients):
                for client in clients:
                    client.poll()
                time.sleep(.02)


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO)
    run(Path(sys.argv[1]), Path(sys.argv[2]), json.loads(Path(sys.argv[3]).read_text()))

