"""Bounded, expiring rate demands for a single atomic source.

The service lock protects this ledger. Callers renew demand on reads/touches;
process death therefore cannot leave a permanent high-rate subscription.
"""
import math
import time


class Demand:
    def __init__(self, limit, *, ttl=2., clock=time.monotonic):
        if not math.isfinite(limit) or limit<=0 or not math.isfinite(ttl) or ttl<=0:
            raise ValueError('invalid demand bounds')
        self.limit,self.ttl,self.clock=limit,ttl,clock
        self.leases=[]

    def renew(self, rate, *, ttl=None):
        if not math.isfinite(rate) or rate<=0:
            raise ValueError('invalid requested rate')
        ttl = self.ttl if ttl is None else ttl
        if not math.isfinite(ttl) or ttl <= 0:
            raise ValueError('invalid demand lifetime')
        rate=min(rate,self.limit)
        now=self.clock()
        # A short heartbeat must not erase an in-flight read's longer lease.
        deadline = now + ttl
        self.leases=[(r,end) for r,end in self.leases if end>now and (r>rate or end>deadline)]
        self.leases.append((rate,deadline))
        if len(self.leases)>64:
            # Bound pathological rate churn conservatively: preserve the peak
            # for at most one lease window, never under-serve a live consumer.
            self.leases=[(max(r for r,_ in self.leases),max(end for _,end in self.leases))]

    def rate(self):
        now=self.clock()
        self.leases=[(r,end) for r,end in self.leases if end>now]
        return max((r for r,_ in self.leases),default=min(1.,self.limit))
