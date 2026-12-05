from concurrent.futures import ThreadPoolExecutor
import threading
import time

from observations.budget import QueueBudget


def test_concurrent_consumers_cannot_exceed_global_or_device_budget():
    budget=QueueBudget(total_bytes=100,device_bytes=40)
    barrier=threading.Barrier(30)
    def allocate(i):
        address=str(i%3)
        barrier.wait()
        return address,budget.reserve(address,10)
    with ThreadPoolExecutor(30) as pool:
        results=list(pool.map(allocate,range(30)))
    snapshot=budget.status()
    assert snapshot['used_bytes']==100
    assert all(n<=40 for n in snapshot['devices'].values())
    for address,accepted in results:
        if accepted:budget.release(address,10)
    assert budget.status()['used_bytes']==0
    assert budget.status()['devices']=={}
    assert budget.reserve('new-device',40)


def test_conversion_waiters_are_fifo_and_waiter_pool_is_bounded():
    from observations.budget import ConversionBudget
    budget=ConversionBudget(total_bytes=100,device_bytes=100,slots=1,device_slots=1,
                            max_waiters=2,max_device_waiters=2)
    assert budget.enter('dev',10)
    order=[]
    def wait(index):
        ok=budget.enter('dev',10,wait_s=2)
        if ok:
            order.append(index)
            time.sleep(.05)
            budget.leave('dev',10)
        return ok
    with ThreadPoolExecutor(2) as pool:
        first=pool.submit(wait,1)
        deadline=time.monotonic()+1
        while budget.status()['waiters']<1 and time.monotonic()<deadline:time.sleep(.005)
        second=pool.submit(wait,2)
        deadline=time.monotonic()+1
        while budget.status()['waiters']<2 and time.monotonic()<deadline:time.sleep(.005)
        assert budget.enter('dev',10,wait_s=1) is False, 'waiter pool must stay bounded'
        budget.leave('dev',10)
        assert first.result(2) and second.result(2)
    assert order==[1,2]
    assert budget.status()['active']==0
    assert budget.status()['used_bytes']==0
    assert budget.status()['waiters']==0
