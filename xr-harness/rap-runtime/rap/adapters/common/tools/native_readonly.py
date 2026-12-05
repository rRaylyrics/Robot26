"""Run the new adapter and public RPC against installed drivers, without writers.

Starts an ephemeral loopback-only gRPC server. No action/reset/stop capability is
registered and shutdown closes owned readers without calling the actuator stop.
"""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
import time

from rap.client import Client
from rap.contracts import Catalogue
from rap.model import dictionary
from rap.public_model import source_revision
from rap.protocol import rap_pb2 as pb
from rap.runtime import Runtime
from rap.server import start_server


async def verify(connect, output, *, backend, probe_path, warmup_s=3):
    adapter = await asyncio.to_thread(connect)
    runtime = Runtime(adapter.capabilities,adapter,adapter,devices=adapter.devices,
                      runtime_id=backend+'-public-model-readonly',env=adapter.env,read_only=True)
    server = None
    report = {'platform':backend,'read_only':True,'reads':[],
              'source_revision':source_revision(),
              'probe_sha256':hashlib.sha256(Path(probe_path).read_bytes()).hexdigest(),
              'verifier_sha256':hashlib.sha256(Path(__file__).read_bytes()).hexdigest()}
    try:
        server,port=await start_server(runtime)
        await asyncio.sleep(warmup_s)  # Bounded initial subscription warmup; no mode switches.
        async with Client(f'127.0.0.1:{port}') as client:
            desc=await client.describe(timeout=20)
            assert all(c.definition.access=='read' for c in desc.capabilities)
            catalogue=Catalogue()
            for body in desc.contracts: catalogue.add(body)
            for cap in desc.capabilities: catalogue.validate(cap)
            report.update(devices=len(desc.devices),capabilities=len(desc.capabilities),
                contracts=len(desc.contracts),status=dictionary(desc.status),
                catalogue_entries=[dictionary(e) for e in desc.catalogue_entries],
                verification=[dict(target=dict(instance_id=c.instance_id,capability=c.capability),
                                   assessment=dictionary(c.verification_status)) for c in desc.capabilities])
            for cap in desc.capabilities:
                if cap.instance_id in ('robot','environment') and cap.definition.kind=='service':continue
                target=pb.TargetRef(instance_id=cap.instance_id,capability=cap.capability)
                row={'target':dictionary(target)}
                try:
                    frame=await client.read(pb.ReadRequest(targets=[target]),timeout=10).read()
                    sample=frame.samples[0]
                    value=dictionary(sample.values)
                    assert sample.timestamp_unix_ns > 0 and sample.clock_id, 'missing sample time/clock'
                    decoded=[]
                    image_payloads=([(sample.data,sample.encoding)] if sample.data else []) + [
                        (base64.b64decode(i['data'],validate=True),i['encoding']) for i in value.get('images',[])]
                    if image_payloads:
                        import cv2
                        import numpy as np
                        for data,encoding in image_payloads:
                            # ROS compressedDepth preserves a transport header;
                            # inspect its embedded PNG without claiming depth-unit conversion.
                            if 'compressedDepth' in encoding:
                                offset=data.find(b'\x89PNG\r\n\x1a\n',0,32)
                                assert offset >= 0, 'compressedDepth has no embedded PNG'
                                data=data[offset:]
                            pixels=cv2.imdecode(np.frombuffer(data,dtype=np.uint8),cv2.IMREAD_UNCHANGED)
                            assert pixels is not None and pixels.size, 'image failed to decode'
                            decoded.append({'shape':list(pixels.shape),'dtype':str(pixels.dtype),'source_encoding':encoding})
                    row.update(ok=True,bytes=len(sample.data),encoding=sample.encoding,
                        timestamp_unix_ns=str(sample.timestamp_unix_ns),clock=sample.clock_id,
                        timestamp_source=sample.timestamp_source,fields=sorted(value),
                        images=[{'target':i['target'],'encoding':i['encoding'],
                            'timestamp_unix_ns':i['timestamp_unix_ns']} for i in value.get('images',[])],
                        streams=value.get('streams',[]),decoded_images=decoded,
                        endpoint=value if cap.capability=='rgb_stream' and 'endpoint' in value else None)
                except Exception as exc:
                    row.update(ok=False,error=str(exc))
                report['reads'].append(row)
            report['successful_reads']=sum(r['ok'] for r in report['reads'])
            report['failed_reads']=sum(not r['ok'] for r in report['reads'])
            assert report['successful_reads']>0, 'no native source was readable'
            assert report['failed_reads']==0, 'one or more declared native reads failed; inspect saved report'
    finally:
        if server: await server.stop(0)
        await runtime.close()
        output.write_text(json.dumps(report,indent=2,ensure_ascii=False)+'\n')
    print(json.dumps({k:v for k,v in report.items() if k not in ('reads','status')},ensure_ascii=False))
