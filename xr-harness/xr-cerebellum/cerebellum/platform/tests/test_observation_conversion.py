import io
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import numpy as np
import pytest
from PIL import Image
from observations.budget import ConversionBudget
from observations.service import Service
from observations.store import SourceKey,ObservationError
from cerebellum_robot.rap_protocol import rap_pb2 as pb


def publish(service,payload,name='camera',size=100):
    key=SourceKey('robot',name,'rgb')
    epoch=service.store.begin(key)
    return service.store.publish(key,epoch,payload,size=size,timestamp_ns=time.time_ns())


def test_oversize_compressed_image_is_rejected_before_pixel_decode(monkeypatch):
    output=io.BytesIO();Image.new('RGB',(32,32)).save(output,format='PNG')
    service=Service(allowed=lambda:[],max_frame_bytes=100)
    sample=publish(service,pb.Sample(data=output.getvalue(),encoding='png').SerializeToString())
    def forbidden(*args,**kwargs):raise AssertionError('pixels decoded before dimension check')
    monkeypatch.setattr(Image.Image,'convert',forbidden)
    try:
        with pytest.raises(ObservationError,match='frame_dimensions_exceed_capacity'):
            service.sample_rgb(sample)
        assert service.conversion_budget.status()['active']==0
        assert service.conversion_budget.status()['used_bytes']==0
    finally:service.close()


def test_concurrent_conversion_rejects_excess_work_and_releases_on_error():
    budget=ConversionBudget(total_bytes=4096,device_bytes=4096,slots=1,device_slots=1)
    service=Service(allowed=lambda:[],conversion_budget=budget,conversion_wait_s=0)
    entered,release=threading.Event(),threading.Event()
    class Slow:
        width=height=8
        def to_ndarray(self,format):
            entered.set();release.wait(2)
            raise ValueError('decoder failed')
    class Good:
        width=height=8
        def to_ndarray(self,format):return np.zeros((8,8,3),dtype=np.uint8)
    bad=publish(service,{'frame':Slow()},'bad')
    good=publish(service,{'frame':Good()},'good')
    try:
        with ThreadPoolExecutor(1) as pool:
            job=pool.submit(service.sample_rgb,bad)
            assert entered.wait(1)
            with pytest.raises(ObservationError,match='conversion_capacity'):
                service.sample_rgb(good)
            assert budget.status()['active']==1
            release.set()
            with pytest.raises(ValueError,match='decoder failed'):job.result(1)
        assert budget.status()['used_bytes']==0
        assert service.sample_rgb(good).shape==(8,8,3)
        assert budget.status()['active']==0
        assert service.sample_jpeg(good).startswith(b'\xff\xd8')
        assert budget.status()['used_bytes']==0
    finally:
        release.set();service.close()


def test_budget_isolates_devices_and_bounds_global_concurrency():
    budget=ConversionBudget(total_bytes=100,device_bytes=60,slots=2,device_slots=1)
    assert budget.enter('one',50)
    assert not budget.enter('one',1)
    assert budget.enter('two',50)
    assert not budget.enter('three',1)
    budget.leave('one',50)
    assert budget.enter('three',40)
    budget.leave('two',50);budget.leave('three',40)
    assert budget.status()['device_active']=={}
    assert budget.status()['used_bytes']==0


def test_native_frame_limit_and_jpeg_failure_release_work_budget(monkeypatch):
    service=Service(allowed=lambda:[],max_frame_bytes=1024)
    class Oversize:
        width=height=100
        def to_ndarray(self,format):raise AssertionError('oversize native frame converted')
    class Good:
        width=height=8
        def to_ndarray(self,format):return np.zeros((8,8,3),dtype=np.uint8)
    oversized=publish(service,{'frame':Oversize()},'large')
    good=publish(service,{'frame':Good()},'small')
    try:
        with pytest.raises(ObservationError,match='frame_dimensions_exceed_capacity'):
            service.sample_rgb(oversized)
        save=Image.Image.save
        def failed_save(*args,**kwargs):raise OSError('encoder failed')
        monkeypatch.setattr(Image.Image,'save',failed_save)
        with pytest.raises(OSError,match='encoder failed'):service.sample_jpeg(good)
        assert service.conversion_budget.status()['active']==0
        assert service.conversion_budget.status()['used_bytes']==0
        monkeypatch.setattr(Image.Image,'save',save)
        assert service.sample_jpeg(good).startswith(b'\xff\xd8')
    finally:service.close()


def test_retirement_during_conversion_rejects_old_pixels_and_releases_budget():
    service=Service(allowed=lambda:[])
    entered,release=threading.Event(),threading.Event()
    class Slow:
        width=height=8
        def to_ndarray(self,format):
            entered.set();release.wait(2)
            return np.zeros((8,8,3),dtype=np.uint8)
    sample=publish(service,{'frame':Slow()})
    try:
        with ThreadPoolExecutor(2) as pool:
            owner=pool.submit(service.sample_rgb,sample)
            assert entered.wait(1)
            waiter=pool.submit(service.sample_rgb,sample)
            service.store.begin(sample.source)
            release.set()
            for result in (owner,waiter):
                with pytest.raises(ObservationError,match='source_replaced'):result.result(1)
        assert service.conversion_budget.status()['active']==0
        assert service.conversion_budget.status()['used_bytes']==0
    finally:
        release.set();service.close()

def test_transient_budget_contention_waits_then_converts():
    budget=ConversionBudget(total_bytes=4096,device_bytes=4096,slots=1,device_slots=1)
    service=Service(allowed=lambda:[],conversion_budget=budget,conversion_wait_s=2.0)
    entered,release=threading.Event(),threading.Event()
    class Slow:
        width=height=8
        def to_ndarray(self,format):
            entered.set();release.wait(2)
            return np.zeros((8,8,3),dtype=np.uint8)
    class Good:
        width=height=8
        def to_ndarray(self,format):return np.zeros((8,8,3),dtype=np.uint8)
    slow=publish(service,{'frame':Slow()},'slow')
    good=publish(service,{'frame':Good()},'good')
    try:
        with ThreadPoolExecutor(2) as pool:
            owner=pool.submit(service.sample_rgb,slow)
            assert entered.wait(1)
            waiter=pool.submit(service.sample_jpeg,good)
            deadline=time.monotonic()+1
            while budget.status()['waiters']==0 and time.monotonic()<deadline:
                time.sleep(.01)
            assert budget.status()['waiters']==1
            assert not waiter.done(), 'contention must wait for the bounded slot, not drop the frame'
            release.set()
            assert owner.result(2).shape==(8,8,3)
            image=waiter.result(2)
            assert image.startswith(b'\xff\xd8')
        status=budget.status()
        assert status['active']==0 and status['used_bytes']==0 and status['waiters']==0
    finally:
        release.set();service.close()


def test_budget_wait_timeout_is_explicit_and_releases_waiter():
    budget=ConversionBudget(total_bytes=4096,device_bytes=4096,slots=1,device_slots=1)
    service=Service(allowed=lambda:[],conversion_budget=budget,conversion_wait_s=.15)
    entered,release=threading.Event(),threading.Event()
    class Slow:
        width=height=8
        def to_ndarray(self,format):
            entered.set();release.wait(2)
            return np.zeros((8,8,3),dtype=np.uint8)
    class Good:
        width=height=8
        def to_ndarray(self,format):return np.zeros((8,8,3),dtype=np.uint8)
    slow=publish(service,{'frame':Slow()},'slow')
    good=publish(service,{'frame':Good()},'good')
    try:
        with ThreadPoolExecutor(1) as pool:
            owner=pool.submit(service.sample_rgb,slow)
            assert entered.wait(1)
            began=time.monotonic()
            with pytest.raises(ObservationError) as info:
                service.sample_rgb(good)
            assert info.value.code=='conversion_capacity'
            assert 'conversion_capacity' in str(info.value)
            assert time.monotonic()-began<1
            assert budget.status()['waiters']==0
            release.set()
            owner.result(2)
        assert budget.status()['active']==0 and budget.status()['used_bytes']==0
    finally:
        release.set();service.close()


def test_wait_cancels_when_source_is_retired_without_leaking_budget():
    budget=ConversionBudget(total_bytes=4096,device_bytes=4096,slots=1,device_slots=1)
    service=Service(allowed=lambda:[],conversion_budget=budget,conversion_wait_s=5.0)
    entered,release=threading.Event(),threading.Event()
    class Slow:
        width=height=8
        def to_ndarray(self,format):
            entered.set();release.wait(2)
            return np.zeros((8,8,3),dtype=np.uint8)
    class Good:
        width=height=8
        def to_ndarray(self,format):return np.zeros((8,8,3),dtype=np.uint8)
    slow=publish(service,{'frame':Slow()},'slow')
    good=publish(service,{'frame':Good()},'good')
    try:
        with ThreadPoolExecutor(2) as pool:
            owner=pool.submit(service.sample_rgb,slow)
            assert entered.wait(1)
            waiter=pool.submit(service.sample_rgb,good)
            deadline=time.monotonic()+1
            while budget.status()['waiters']==0 and time.monotonic()<deadline:
                time.sleep(.01)
            assert budget.status()['waiters']==1
            service.store.begin(good.source)  # retire/replace the waiting source
            began=time.monotonic()
            with pytest.raises(ObservationError) as info:
                waiter.result(2)
            assert info.value.code=='source_replaced'
            assert time.monotonic()-began<1
            release.set()
            owner.result(2)
        assert budget.status()['active']==0 and budget.status()['used_bytes']==0
        assert budget.status()['waiters']==0
    finally:
        release.set();service.close()


def test_permanently_oversized_conversion_fails_without_waiting():
    budget=ConversionBudget(total_bytes=1024,device_bytes=1024,slots=1,device_slots=1)
    service=Service(allowed=lambda:[],conversion_budget=budget,conversion_wait_s=5.0)
    class Large:
        width=height=64
        def to_ndarray(self,format):return np.zeros((64,64,3),dtype=np.uint8)
    sample=publish(service,{'frame':Large()},'large')
    try:
        began=time.monotonic()
        with pytest.raises(ObservationError) as info:
            service.sample_rgb(sample)
        assert info.value.code=='conversion_capacity'
        assert 'conversion_capacity' in str(info.value)
        assert time.monotonic()-began<.5
        assert budget.status()['active']==0 and budget.status()['used_bytes']==0
    finally:service.close()


def test_retained_native_frames_do_not_create_per_frame_thread_pools():
    import av
    import os
    import pathlib
    import subprocess
    import sys
    if not pathlib.Path('/proc/self/task').exists() or 'threads=' not in (av.VideoFrame.reformat.__doc__ or ''):
        pytest.skip('PyAV scaling-thread regression requires Linux and the threads option')
    script = '''
import json,pathlib,time,av,numpy
from observations.service import Service
from observations.store import SourceKey
service=Service(allowed=lambda:[])
frames=[]
for i in range(12):
    frame=av.VideoFrame(1280,720,'yuv420p')
    for plane,value in zip(frame.planes,(81,90,240)):plane.update(bytes([value])*plane.buffer_size)
    frames.append(frame)
before=len(list(pathlib.Path('/proc/self/task').iterdir()))
try:
    for i,frame in enumerate(frames):
        key=SourceKey('robot','camera.'+str(i),'rgb');epoch=service.store.begin(key)
        sample=service.store.publish(key,epoch,{'frame':frame},size=1280*720*3,timestamp_ns=time.time_ns())
        pixels=service.sample_rgb(sample)
        assert pixels.shape==(720,1280,3) and not pixels.flags.writeable
        assert pixels[100,100,0]>240 and pixels[100,100,1]<10
    after=len(list(pathlib.Path('/proc/self/task').iterdir()))
    print(json.dumps({'before':before,'after':after}))
finally:service.close()
'''
    result=subprocess.run([sys.executable,'-c',script],capture_output=True,text=True,check=True,
        env={**os.environ,'PYTHONPATH':os.pathsep.join(sys.path)},timeout=30)
    import json
    counts=json.loads(result.stdout.strip().splitlines()[-1])
    assert counts['after']-counts['before']<=3,counts
