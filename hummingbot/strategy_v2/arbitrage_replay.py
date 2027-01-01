"""Offline, inventory-constrained replay of timestamped paper depth."""
import argparse
import json
from datetime import datetime
from decimal import ROUND_DOWN, Decimal
from itertools import permutations
from pathlib import Path

import yaml

from hummingbot.strategy_v2.arbitrage_journal import Journal
from hummingbot.strategy_v2.smart_arbitrage import BPS, Venue, optimise

D = Decimal


def snapshot(row, wallets):
    def levels(side):
        return tuple((D(price), D(size)) for price, size in side)

    name = row["name"]
    wallet = wallets.setdefault(name, [D(row["cash"]), D(row["base"])])
    return Venue(name, levels(row["bids"]), levels(row["asks"]), *wallet, D(row["maker"]), D(row["taker"]))


def execute(venue, wallet, buying, quantity, limit=None, ahead=D(0)):
    """Take displayed liquidity, or require a cross past the resting queue."""
    rate = (venue.maker if limit else venue.taker) / BPS
    filled = D(0)
    for price, size in venue.asks if buying else venue.bids:
        if limit:
            if (price > limit if buying else price < limit):
                break
            skipped = min(ahead, size)
            ahead -= skipped
            size -= skipped
            price = limit
        unit = price * (1 + rate if buying else 1 - rate)
        amount = min(size, quantity - filled, wallet[0] / unit if buying else wallet[1])
        wallet[0] += (-amount if buying else amount) * unit
        wallet[1] += amount if buying else -amount
        filled += amount
        if filled == quantity:
            break
    return filled


def replay(rows, config, latency=1.0, queue_fraction=D(1), max_gap=5.0):
    """One outstanding cycle. Stop on unmatched inventory instead of pricing it as profit."""
    if not 0 < latency <= max_gap or not D(0) <= queue_fraction <= 1:
        raise ValueError("Invalid latency or queue fraction")

    def quantize(_, amount):
        return amount.quantize(D("1e-7"), rounding=ROUND_DOWN)

    wallets = {}
    route = None
    stage = "idle"
    due = float("-inf")
    first = last = None
    count = cycles = partials = gaps = 0
    residual = net = D(0)
    for now, data in rows:
        if data["pair"] != config.pair:
            raise ValueError("Mixed trading pairs")
        if last is not None and now <= last:
            raise ValueError("Expected strictly increasing sample times")
        if last is not None and now - last > max_gap:
            gaps += 1
            if route:
                stage = "gap during execution"
                break
        if first is None:
            first = now
        count += 1
        last = now
        venues = {v.name: v for v in (snapshot(r, wallets) for r in data["venues"])}
        if venues.keys() != config.schedules.keys():
            raise ValueError("Venue mismatch")
        if now < due:
            continue
        if not route:
            options = []
            for buy, sell in permutations(venues.values()):
                makers = [None] if config.mode == "paired" else [buy.name, sell.name]
                if config.mode in ("scan", "auto"):
                    makers.append(None)
                for maker in makers:
                    candidate = optimise(buy, sell, maker, config, quantize)
                    if candidate:
                        options.append(candidate)
            if options:
                route = max(options, key=lambda r: r.score)
                start_cash = sum(w[0] for w in wallets.values())
                stage = "maker" if route.maker else "paired"
                if route.maker:
                    v = venues[route.maker]
                    maker_buy = route.maker == route.buy
                    limit, size = (v.bids if maker_buy else v.asks)[0]
                    ahead = size * queue_fraction
                    expiry = now + config.maker_timeout
                due = now + latency
            continue
        if stage == "maker":
            if now >= expiry:
                route, stage = None, "idle"
                continue
            filled = execute(venues[route.maker], wallets[route.maker], maker_buy, route.quantity, limit, ahead)
            if not filled:
                continue
            partials += int(filled < route.quantity)
            residual = filled if maker_buy else -filled
            stage, due = "hedge", now + latency
            continue
        if stage == "paired":
            bought = execute(venues[route.buy], wallets[route.buy], True, route.quantity)
            sold = execute(venues[route.sell], wallets[route.sell], False, route.quantity)
            partials += int(min(bought, sold) < route.quantity)
            residual = bought - sold
        else:
            buying = residual < 0
            name = route.buy if buying else route.sell
            amount = execute(venues[name], wallets[name], buying, abs(residual))
            partials += int(amount < abs(residual))
            residual += amount if buying else -amount
        if residual:
            if stage == "recovery":
                stage = "unmatched inventory"
                break
            stage, due = "recovery", now + latency
            continue
        net += sum(w[0] for w in wallets.values()) - start_cash
        cycles += 1
        route, stage, due = None, "idle", now + config.cooldown
    return dict(samples=count, first=first, last=last, gaps=gaps, closed=cycles, partials=partials,
                realised=net, residual=residual, state=stage, balances=wallets)


def instant(value):
    dt = datetime.fromisoformat(value)
    if dt.tzinfo is None:
        raise argparse.ArgumentTypeError("Provide an explicit UTC offset")
    return dt.timestamp()


def main():
    from scripts.smart_arbitrage import SmartArbitrageConfig

    parser = argparse.ArgumentParser()
    parser.add_argument("config", type=Path)
    parser.add_argument("start", type=instant)
    parser.add_argument("end", type=instant)
    parser.add_argument("--latency", type=float, default=1)
    parser.add_argument("--queue", type=D, default=D(1))
    args = parser.parse_args()
    cfg = SmartArbitrageConfig(**yaml.safe_load(args.config.read_text()))
    if not Path(cfg.journal_path).is_file() or args.start >= args.end:
        parser.error("Check journal path and time window")
    log = Journal(cfg.journal_path)
    try:
        rows = ((ts, r) for ts, r in log.rows("book", args.start, args.end) if ts < args.end)
        result = replay(rows, cfg, args.latency, args.queue)
        if result["samples"]:
            result["start_gap_seconds"] = result["first"] - args.start
            result["end_gap_seconds"] = args.end - result["last"]
        if not result["samples"]:
            parser.error("No recorded depth in window")
        print(json.dumps(result, default=str, indent=2))
    finally:
        log.db.close()


if __name__ == "__main__":
    main()
