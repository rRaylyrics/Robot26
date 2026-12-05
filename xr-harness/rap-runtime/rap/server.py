"""Serve a RoboDojo instance over RAP."""
import argparse
import asyncio
import signal
import os
import socket
import json
from pathlib import Path

import grpc

from .model import GRPC_OPTIONS
from .protocol import rap_pb2_grpc as rpc
from .runtime import Runtime
from .service import RAPService
from .io import CapabilityIO
from .read_capacity import ReadCapacity, auto_or_positive

async def start_server(runtime, bind="127.0.0.1:0"):
    server = grpc.aio.server(options=GRPC_OPTIONS,
                             maximum_concurrent_rpcs=runtime.read_capacity.maximum_concurrent_rpcs)
    runtime.io = CapabilityIO(runtime, runtime.io_providers)
    rpc.add_RAPServicer_to_server(RAPService(runtime.io), server)
    port = server.add_insecure_port(bind)
    if not port:
        raise RuntimeError(f"cannot bind {bind}")
    await server.start()
    return server, port


async def serve(args):
    capacity = ReadCapacity.resolve(
        max_subscribers=getattr(args, 'read_max_subscribers', None),
        max_sources=getattr(args, 'read_max_sources', None),
        buffer_mib=getattr(args, 'read_buffer_mib', None),
        native_workers=getattr(args, 'read_native_workers', None),
        operation_reserve=getattr(args, 'read_operation_reserve', 32),
        send_timeout_s=getattr(args, 'read_send_timeout', 10.))
    from .adapters.robodojo.adapter import RoboDojoAdapter
    from .catalogue import load_registry

    # Reject malformed governance input before opening a device driver.
    registry = load_registry(Path(args.contract_catalogue) if args.contract_catalogue else None)
    adapter = await asyncio.to_thread(
        RoboDojoAdapter.launch,
        root=args.robodojo_root, python=args.worker_python, task=args.task,
        seed=args.layout_seed, device=args.device, log_dir=args.output,
        rgb_stream_bind=args.rgb_stream_bind, rgb_stream_url=args.rgb_stream_url,
        whep_bind=args.whep_bind, whep_url=args.whep_url, whep_udp_port=args.whep_udp_port,
    )
    runtime = server = nodes = None
    try:
        opening = getattr(args, 'normalized_gripper', None)
        if opening is None:
            from .adapters.robodojo.constants import ARMS
            maps = adapter.worker.info.get('gripper_opening_maps') or {}
            opening = all(arm in maps for arm in ARMS)
        if opening:
            from .adapters.robodojo.policy import opening_interface
            adapter = opening_interface(adapter)
        from .adapters.common.arm_group import ArmGroup
        config = json.loads(Path(args.policy_config).read_text()) if args.policy_config else None
        adapter = ArmGroup(adapter, 'robodojo', config)
        runtime = Runtime(adapter.capabilities, adapter, adapter, devices=adapter.devices,
                          runtime_id=args.runtime_id, env=adapter.env, read_only=args.read_only,
                          contract_registry=registry, verification_reports=args.verification_report,
                          describe_channels=getattr(adapter, "describe_channels", None),
                          describe_channels_managed=getattr(adapter, "describe_channels_managed", ()),
                          read_capacity=capacity,
                          operation_journal=getattr(args, "operation_journal", None))
        server, port = await start_server(runtime, args.bind)
        print(f"RAP Describe/Write/Read listening on {args.bind} (port {port}, adapter={args.adapter})", flush=True)
        print(f"RAP read capacity: subscribers={capacity.max_subscribers}, sources={capacity.max_sources}, "
              f"buffer_mib={capacity.buffer_bytes // (1024 * 1024)}, native_workers={capacity.native_workers}, "
              f"operation_reserve={capacity.operation_reserve}, send_timeout_s={capacity.send_timeout_s}", flush=True)
        if args.node_http_bind:
            from .nodes import serve_nodes
            host = args.bind.rsplit(':', 1)[0]
            address = f"{'127.0.0.1' if host == '0.0.0.0' else '[::1]' if host == '[::]' else host}:{port}"
            nodes = serve_nodes(address, args.node_http_bind)
            print(f"RAP node URLs http://{args.node_http_bind}/rap", flush=True)
        stopped = asyncio.Event()
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            loop.add_signal_handler(sig, stopped.set)
        await stopped.wait()
    finally:
        if nodes:
            await asyncio.to_thread(nodes.shutdown)
            nodes.server_close()
            nodes.channel.close()
        if server:
            await server.stop(1)
        if runtime:
            await runtime.close()
        else:
            await asyncio.to_thread(adapter.close)


def build_parser():
    parser = argparse.ArgumentParser(description="RAP device capabilities over Describe/Write/Read")
    parser.add_argument("--adapter", choices=["robodojo"], default="robodojo")
    parser.add_argument('--read-only', action='store_true', help='Register only readable capabilities; never invoke actuator stop on shutdown')
    for flag, env, help_text in (
            ('max-subscribers', 'MAX_SUBSCRIBERS', 'Concurrent data Read subscriptions'),
            ('max-sources', 'MAX_SOURCES', 'Distinct shared snapshot sources'),
            ('buffer-mib', 'BUFFER_MIB', 'Shared snapshot and outgoing Read protobuf budget, MiB'),
            ('native-workers', 'NATIVE_WORKERS', 'Concurrent native read calls; honor backend owner semantics')):
        parser.add_argument('--read-' + flag, type=auto_or_positive,
                            default=os.environ.get('RAP_READ_' + env, 'auto'),
                            help=help_text + '; positive integer or auto (effective CPU/memory profile)')
    parser.add_argument('--read-operation-reserve', type=int,
                        default=os.environ.get('RAP_READ_OPERATION_RESERVE', 32),
                        help='Independent execution-progress Read slots (positive integer)')
    parser.add_argument('--read-send-timeout', type=float,
                        default=os.environ.get('RAP_READ_SEND_TIMEOUT', 10.),
                        help='Maximum seconds blocked sending one Read frame (positive, finite)')
    parser.add_argument('--operation-journal', type=Path, default=os.environ.get('RAP_OPERATION_JOURNAL'),
                        help='SQLite path in a private persistent directory for native Write receipts')
    parser.add_argument('--policy-config', help='Calibrated dual-arm task-frame binding JSON; enables arm.move_eef')
    parser.add_argument('--normalized-gripper', action=argparse.BooleanOptionalAction, default=None,
        help='Publish physical-opening contracts from backend calibration. RoboDojo enables this when calibration is available.')
    parser.add_argument('--contract-catalogue', help='Operator-reviewed contract catalogue JSON; defaults to bundled draft catalogue')
    parser.add_argument('--verification-report', action='append', default=[], type=Path,
                        help='Explicitly trusted local conformance report; repeat as needed. No remote report fetching.')
    parser.add_argument("--runtime-id", default=os.environ.get("RAP_RUNTIME_ID") or socket.gethostname())
    parser.add_argument("--bind", default="127.0.0.1:50055")
    parser.add_argument("--node-http-bind", default=os.environ.get("RAP_NODE_HTTP_BIND"),
                        help="Optional device-node HTTP listener, e.g. 127.0.0.1:50058")
    parser.add_argument("--robodojo-root", default=os.environ.get("ROBODOJO_ROOT"))
    parser.add_argument("--worker-python", default=os.environ.get("ROBODOJO_PYTHON"))
    parser.add_argument("--task", default="stack_bowls")
    parser.add_argument("--layout-seed", type=int, default=0)
    parser.add_argument("--device", default="cuda:0")
    parser.add_argument("--output", default=".rap/robodojo")
    parser.add_argument("--rgb-stream-bind", default=os.environ.get("RAP_RGB_STREAM_BIND"),
                        help="Optional MJPEG listener, e.g. 0.0.0.0:50057")
    parser.add_argument("--rgb-stream-url", default=os.environ.get("RAP_RGB_STREAM_URL"),
                        help="Client-reachable public base URL, e.g. http://192.168.1.10:53158")
    parser.add_argument("--whep-bind", default=os.environ.get("RAP_WHEP_BIND"),
                        help="Optional WHEP HTTP listener, e.g. 0.0.0.0:8889")
    parser.add_argument("--whep-url", default=os.environ.get("RAP_WHEP_URL"),
                        help="Client-reachable WHEP base URL; its hostname is advertised to ICE")
    parser.add_argument("--whep-udp-port", type=int, default=int(os.environ.get("RAP_WHEP_UDP_PORT", "8189")),
                        help="WebRTC UDP port; publish the same external port with Docker")
    return parser


def main():
    asyncio.run(serve(build_parser().parse_args()))


if __name__ == "__main__":
    main()
