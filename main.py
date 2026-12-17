"""Deterministic Pump.fun replay/v2 strategy. No external I/O except JSON lines."""
import sys, json
from collections import deque

SOL = 10**9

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

    def step(self,b):
        s = int(b["slot"])
        if s >= self.sweep:
            self.tape = {m:q for m,q in self.tape.items() if s-q[-1][0]<=80}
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
                q = self.tape.get(m)
                if q is None:
                    q = self.tape[m] = deque(maxlen=64)
                v = int(e.get("virtual_quote_reserves") or e["virtual_sol_reserves"])
                r = int(e.get("real_quote_reserves") or e["real_sol_reserves"])
                a = int(e.get("quote_amount") or e["sol_amount"])
                q.append((s,e["user"],a if e["is_buy"] else -a,v))
                touched[m] = r
        cash = int(b["account"]["cash_lamports"])
        pos = b["account"]["positions"]
        occupied = {p["mint"] for p in pos} | set(self.pending)
        free = cash - sum(self.pending.values()) - (len(occupied)+2)*self.fee
        marks = {x["mint"]:x for x in b["marks"]}
        equity = cash
        exits, orders = [], []
        for p in pos:
            m = p["mint"]
            x = marks[m]
            n,c = int(p["token_amount"]),int(p["cost_lamports"])
            value = int(x["virtual_quote_reserves"])*n//(int(x["virtual_token_reserves"])+n)
            value = max(0,value*(10000-self.rate)//10000-self.fee)
            equity += value
            start,peak = self.held.get(m,(s,c))
            peak = max(peak,value)
            self.held[m] = start,peak
            if m in self.pending:
                continue
            trail = 88 if peak*10>13*c else 92
            sell = (value*100<91*c or value*100<peak*trail or
                    s-int(x["slot"])>35 or s-start>360 or
                    (s-start>45 and value<c) or int(x["real_token_reserves"])==0)
            exits.append((not sell,value*10000//max(c,1),m,n))
        self.high = max(self.high,equity)
        self.stop |= equity*100 < self.high*82
        limit = self.caps["max_orders_per_batch"]
        def send(m,side,key,amount,slip):
            orders.append(dict(side=side,mint=m,client_id=f"p{b['seq']}-{len(orders)}",
                               max_slippage_bps=slip,**{key:str(amount)}))
            self.pending[m] = amount+self.fee if side=="buy" else 0
        for hold,_,m,n in sorted(exits):
            if len(orders)<limit and (self.stop or not hold):
                send(m,"sell","token_amount",n,1800 if hold or self.stop else 1200)
        room = min(limit-len(orders),self.caps["max_open_positions"]-len(occupied))
        if room>0 and not self.stop:
            signals = []
            for m,r in touched.items():
                if m in occupied or self.cool.get(m,0)>s or r<2*SOL:
                    continue
                q = self.tape[m]
                while s-q[0][0]>24:
                    q.popleft()
                if len(q)<5 or q[-1][2]<=0 or s-q[0][0]<3:
                    continue
                buyers = {}
                sold = 0
                for _,u,a,_ in q:
                    if a>0:
                        buyers[u] = buyers.get(u,0)+a
                    else:
                        sold -= a
                bought = sum(buyers.values())
                gain = (q[-1][3]-q[0][3])*10000//max(1,q[0][3])
                if self.mode=="flow":
                    if (len(buyers)<4 or bought<800000000 or sold*5>bought*2
                        or max(buyers.values())*2>bought or not 120<=gain<=1500):
                        continue
                elif self.mode=="dip":
                    if gain>=-100:
                        continue
                elif gain<120:
                    continue
                score = min(len(buyers),15)*80 + gain - sold*500//max(1,bought)
                signals.append((-(score+300*(len(self.seen)<40 and m not in self.seen)),m,r))
            for _,m,r in sorted(signals):
                size = min(free-self.fee,equity//40,r*self.caps["max_order_bps_of_real_reserve"]//10000)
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
