"""Paper-trade a Pump.fun replay through its JSON-lines protocol."""
import json
import sys
from collections import deque

SOL = 1_000_000_000
BPS = 10_000
LOOKBACK = 24


def quote_value(event, field, legacy):
    value = event.get(field)
    return int(event[legacy] if value is None else value)


class TradeWindow:
    def __init__(self):
        self.trades = deque(maxlen=64)

    def record(self, slot, event):
        amount = quote_value(event, "quote_amount", "sol_amount")
        reserve = quote_value(event, "virtual_quote_reserves", "virtual_sol_reserves")
        if self.trades and slot - self.trades[-1][0] > LOOKBACK:
            self.trades.clear()
        self.trades.append((slot, event["user"], amount if event["is_buy"] else -amount, reserve))

    def score(self, slot, mode):
        while self.trades and slot - self.trades[0][0] > LOOKBACK:
            self.trades.popleft()
        if len(self.trades) < 5:
            return None

        first, last = self.trades[0], self.trades[-1]
        if last[2] <= 0 or last[0] - first[0] < 3:
            return None

        buyers = {}
        sold = recent_flow = 0
        for trade_slot, wallet, amount, _ in self.trades:
            if amount > 0:
                buyers[wallet] = buyers.get(wallet, 0) + amount
            else:
                sold -= amount
            if slot - trade_slot <= 6:
                recent_flow += amount

        bought = sum(buyers.values())
        gain = (last[3] - first[3]) * BPS // max(1, first[3])
        if mode == "flow":
            if len(buyers) < 4 or bought < 800_000_000 or recent_flow <= 0:
                return None
            if sold * 5 > bought * 2 or max(buyers.values()) * 2 > bought:
                return None
            if not 120 <= gain <= 1500:
                return None
        elif mode == "dip":
            if gain >= -100:
                return None
        elif gain < 120:
            return None

        confirmation = min(180, recent_flow * 180 // max(1, bought))
        return min(len(buyers), 15) * 80 + gain + confirmation - sold * 500 // max(1, bought)


class Bot:
    def __init__(self, hello, mode="flow"):
        self.mode = mode
        self.caps = hello["caps"]
        self.fee = sum(int(hello["fees"][k+"_fee_lamports"]) for k in ("base","priority"))
        self.rate = sum(hello["fees"][k+"_bps_fallback"] for k in ("creator","protocol"))
        self.high = int(hello["capital"]["lamports"])
        self.tape, self.pending, self.held, self.cool = {}, {}, {}, {}
        self.seen = set()
        self.sweep = -1
        self.stop = False

    def mark_positions(self, slot, positions, marks):
        """Return estimated liquidation value and exits ordered by urgency."""
        total_value = 0
        exits = []
        active = {position["mint"] for position in positions}
        self.held = {mint: state for mint, state in self.held.items() if mint in active}
        for position in positions:
            mint = position["mint"]
            mark = marks.get(mint)
            amount = int(position["token_amount"])
            cost = int(position["cost_lamports"])
            opened, peak = self.held.get(mint, (slot, cost))
            if mark is None:
                total_value += cost
                continue

            quote = int(mark["virtual_quote_reserves"])
            tokens = int(mark["virtual_token_reserves"])
            gross = quote * amount // (tokens + amount)
            value = max(0, gross * (BPS - self.rate) // BPS - self.fee)
            total_value += value
            peak = max(peak, value)
            self.held[mint] = opened, peak
            if mint in self.pending:
                continue

            age = slot - opened
            depleted = int(mark["real_token_reserves"]) == 0
            stale = slot - int(mark["slot"]) > 35
            hard_stop = value * 100 < 91 * cost
            trail_percent = 88 if peak * 10 > 13 * cost else 92
            trailing_stop = value * 100 < peak * trail_percent
            stalled = age > 45 and value < cost
            must_exit = depleted or stale or hard_stop or trailing_stop or stalled or age > 360
            urgency = 0 if depleted or hard_stop else 1 if must_exit else 2
            exits.append((urgency, value * BPS // max(cost, 1), mint, amount))

        return total_value, sorted(exits)

    def step(self,b):
        s = int(b["slot"])
        if s >= self.sweep:
            self.tape = {
                mint: window for mint, window in self.tape.items()
                if window.trades and s - window.trades[-1][0] <= 80
            }
            self.cool = {m:t for m,t in self.cool.items() if t>s}
            self.sweep = s+100
        for f in b["fills"]:
            m = f["mint"]
            self.pending.pop(m,None)
            if f["status"]=="filled":
                if f["side"]=="buy":
                    self.seen.add(m)
                else:
                    self.cool[m] = s+450
                    self.held.pop(m,None)
            elif f["side"]=="buy":
                self.cool[m] = s+10
        touched = {}
        for e in b["events"]:
            m = e["mint"]
            if e["event"]=="CompleteEvent":
                self.tape.pop(m,None)
                touched.pop(m,None)
                self.cool[m] = s+500
            elif e["event"]=="TradeEvent":
                window = self.tape.get(m)
                if window is None:
                    window = self.tape[m] = TradeWindow()
                window.record(s, e)
                touched[m] = quote_value(e, "real_quote_reserves", "real_sol_reserves")
        cash = int(b["account"]["cash_lamports"])
        pos = b["account"]["positions"]
        occupied = {p["mint"] for p in pos} | set(self.pending)
        free = cash - sum(self.pending.values()) - (len(occupied)+2)*self.fee
        marks = {x["mint"]:x for x in b["marks"]}
        position_value, exits = self.mark_positions(s, pos, marks)
        equity = cash + position_value
        orders = []
        self.high = max(self.high,equity)
        self.stop |= equity*100 < self.high*82
        limit = self.caps["max_orders_per_batch"]
        def send(m,side,key,amount,slip):
            orders.append(dict(side=side,mint=m,client_id=f"p{b['seq']}-{len(orders)}",
                               max_slippage_bps=slip,**{key:str(amount)}))
            self.pending[m] = amount+self.fee if side=="buy" else 0
        for urgency, _, mint, amount in exits:
            if len(orders) == limit or (urgency == 2 and not self.stop):
                break
            slippage = 1800 if urgency == 0 or self.stop else 1200
            send(mint, "sell", "token_amount", amount, slippage)
        room = min(limit-len(orders),self.caps["max_open_positions"]-len(occupied))
        if room>0 and not self.stop:
            signals = []
            for m,r in touched.items():
                if m in occupied or self.cool.get(m,0)>s or r<2*SOL:
                    continue
                score = self.tape[m].score(s, self.mode)
                if score is None:
                    continue
                signals.append((-(score+300*(len(self.seen)<40 and m not in self.seen)),m,r))
            for _,m,r in sorted(signals):
                exposure = equity // (65 if self.mode == "flow" else 40)
                reserve_limit = r * self.caps["max_order_bps_of_real_reserve"] // BPS
                size = min(free - self.fee, exposure, reserve_limit)
                if size<max(10000000,40*self.fee):
                    continue
                send(m,"buy","quote_lamports",size,350)
                free -= size+self.fee
                room -= 1
                if not room:
                    break
        return dict(type="reply",seq=b["seq"],orders=orders)

if __name__=="__main__":
    for line in sys.stdin.buffer:
        msg = json.loads(line)
        if msg["type"]=="hello":
            bot = Bot(msg)
        elif msg["type"]=="done":
            break
        else:
            print(json.dumps(bot.step(msg),separators=(",",":")),flush=True)
