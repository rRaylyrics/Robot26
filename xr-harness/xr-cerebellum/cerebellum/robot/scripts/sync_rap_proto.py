"""Sync both platform clients from the generated RAP protocol source."""
from pathlib import Path
import hashlib
import subprocess
import sys

if len(sys.argv) < 2:
    raise SystemExit('Usage: sync_rap_proto.py EXTERNAL_PINNED_RAP_CHECKOUT --v3')
upstream = Path(sys.argv[1]).resolve()
source = upstream / 'rap/protocol'
if not source.is_dir():
    source = upstream / 'src/rap/protocol'  # Explicit older checkout only.
proto = (source / 'rap.proto').read_text()
expected = 'rap.v3' if '--v3' in sys.argv else 'rap.v2'
if f'package {expected};' not in proto:
    raise SystemExit(f'Source is not {expected}; use --v3 for the current independent RAP Runtime')
if expected == 'rap.v2' and 'google.protobuf.Struct native_wire = 3;' not in proto:
    raise SystemExit('Legacy source lacks the platform additive native_wire field; refusing to remove IPC evidence')
root = Path(__file__).resolve().parents[2]
if '--v3' in sys.argv:
    target = root / 'robot/src/cerebellum_robot/rap_v3_protocol'
    target.mkdir(exist_ok=True)
    (target / '__init__.py').touch()
    loader = (root / 'robot_mcp/src/robot_toolset_mcp/rap_protocol/descriptor_namespace.py').read_text()
    loader = loader.replace('RAP v2', 'RAP v3').replace('rap.v2', 'rap.v3')
    loader = loader.replace('robot_toolset_mcp/rap_protocol', 'cerebellum_robot/rap_v3_protocol')
    loader = loader.replace('robot_toolset_mcp.rap.v3', 'cerebellum_robot.rap.v3')
    (target / 'descriptor_namespace.py').write_text(loader)
    for name in ('rap.proto', 'rap_pb2.py', 'rap_pb2_grpc.py'):
        text = (source / name).read_text().replace('from rap.protocol import rap_pb2', 'from . import rap_pb2')
        text = text.replace("'rap.protocol.rap_pb2'", "'cerebellum_robot.rap_v3_protocol.rap_pb2'")
        if name == 'rap_pb2.py':
            text = text.replace('DESCRIPTOR = _descriptor_pool.Default().AddSerializedFile(',
                'from .descriptor_namespace import add_serialized_file\nDESCRIPTOR = add_serialized_file(')
        (target / name).write_text(text)
    revision = subprocess.check_output(['git', '-C', sys.argv[1], 'rev-parse', 'HEAD'], text=True).strip()
    (target / 'SOURCE.md').write_text(f'RAP v3 client wire snapshot; upstream {revision}.\n'
        'Regenerate with `python cerebellum/robot/scripts/sync_rap_proto.py PATH_TO_RAP --v3`.\n'
        f'Proto SHA256: {hashlib.sha256((source / "rap.proto").read_bytes()).hexdigest()}\n')
    sys.exit(0)
for project, package in (("robot", "cerebellum_robot"), ("robot_mcp", "robot_toolset_mcp")):
    target = root / project / "src" / package / "rap_protocol"
    for name in ("rap.proto", "rap_pb2.py", "rap_pb2_grpc.py"):
        text = (source / name).read_text()
        text = text.replace("from rap.protocol import rap_pb2", "from . import rap_pb2")
        text = text.replace("'rap.protocol.rap_pb2'", repr(package + ".rap_protocol.rap_pb2"))
        if project == "robot_mcp" and name == "rap_pb2.py":
            text = text.replace(
                "DESCRIPTOR = _descriptor_pool.Default().AddSerializedFile(",
                "from .descriptor_namespace import add_serialized_file as _add_serialized_file\n\n"
                "DESCRIPTOR = _add_serialized_file(")
        (target / name).write_text(text)
    (target / 'SOURCE.md').write_text(
        'RAP v2 protocol snapshot from RAP Runtime.\n\n'
        f'Proto SHA-256: `{hashlib.sha256((source / "rap.proto").read_bytes()).hexdigest()}`.\n\n'
        'Copied from an explicitly supplied external RAP v2 checkout; no Runtime source is bundled.\n'
        'Includes local backwards-compatible v2 extensions; this is not a published upstream revision.\n\n'
        'From the platform root, regenerate the source bindings and sync both client snapshots:\n\n'
        '```sh\npython cerebellum/robot/scripts/sync_rap_proto.py EXTERNAL_PINNED_RAP_V2_CHECKOUT\n```\n\n'
        'Use the repository grpcio-tools 1.78.0 dependency. The sync script adapts package imports '
        'and the Robot MCP descriptor namespace loader; wire paths and field numbers are unchanged. '
        'Do not edit generated bindings directly.\n')
