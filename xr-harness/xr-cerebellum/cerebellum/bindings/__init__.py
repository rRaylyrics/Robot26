"""XR Harness 通道层（bindings）：机器档案 + 厂商绑定 + 总线（L1.5 叶子包）。

对外只有这些名字；各族绑定实现（`vendor_camera/input/telemetry/task/record/diag`）
在 M2/M3 落地。纪律：厂商 topic/service 字面量只允许出现在本包与
`machine_profiles/`（迁移期由 deploy/gate.sh 棘轮守门，2026-10-08 门禁拆除后靠 review；台账见 docs/BINDINGS_MIGRATION.md）。

典型用法（消费方一律走总线，不直接摸传输）：

```python
from bindings import open_bus

with open_bus() as bus:                 # 按 XR_HARNESS_MACHINE 载入档案
    pose = bus.read("arm.left.pose").value
    bus.compare("arm.left.pose", legacy_pose)   # shadow 双跑（D4）
```

族开关：`CEREBELLUM_BUS_<FAMILY>=off|shadow|on`（缺省 off，默认不改变任何现有行为）。

迁移台账：`cerebellum/docs/BINDINGS_MIGRATION.md`。
"""

from .bus import (  # noqa: F401
    BUS_ENV_PREFIX,
    FAMILIES,
    MODES,
    ChannelBus,
    ChannelReading,
    ChannelUnavailable,
    ComparisonStats,
    family_mode,
    family_of,
    open_bus,
)
from .decoders import (  # noqa: F401
    CANONICAL_FIELDS,
    DecodeError,
    canonical_fields,
    decode_message,
    decoder_for,
)
from .frame_source import (  # noqa: F401
    FRAME_FIELDS,
    CallableFrameSource,
    ChannelFrameSource,
    FrameError,
    FrameSet,
    FrameSource,
    normalize_frame,
    normalize_frames,
    rgb_views,
    stream_bytes,
)
from .registry import (  # noqa: F401
    DEFAULT_MACHINE,
    MACHINE_ENV,
    ProfileError,
    default_catalog_path,
    default_profiles_dir,
    default_registry_path,
    list_machine_profiles,
    load_capability_catalog,
    load_machine_profile,
    load_registry,
    machine_id,
    machine_summary,
    resolve_capabilities,
    resolve_channels,
)
from .transports import (  # noqa: F401
    CallableTransport,
    FakeTransport,
    GrpcServiceTransport,
    Ros2TopicTransport,
    Transport,
    TransportError,
    TransportUnavailable,
    build_transport,
    value_equal,
)
from .vendor_camera import (  # noqa: F401
    CAMERA_CHANNELS,
    CANONICAL_STREAMS,
    DEPTH_STREAM,
    LEGACY_STREAM_ALIASES,
    RGB_STREAMS,
    camera_channel_names,
    camera_stream_keys,
    camera_table as camera_channel_table,
    camera_topics,
    canonical_stream,
    is_rgb_stream,
)
from .vendor_state import (  # noqa: F401
    CONTROL_STATE_CHANNELS,
    MASTER_STATE_CHANNELS,
    STATE_CHANNELS,
    reader_topics,
    state_channel_names,
    state_reader_keys,
    state_table,
    state_topics,
    validate_state_bindings,
)

__all__ = [
    "BUS_ENV_PREFIX",
    "CAMERA_CHANNELS",
    "CANONICAL_FIELDS",
    "CANONICAL_STREAMS",
    "CallableFrameSource",
    "CallableTransport",
    "ChannelBus",
    "ChannelFrameSource",
    "ChannelReading",
    "ChannelUnavailable",
    "ComparisonStats",
    "DEFAULT_MACHINE",
    "DEPTH_STREAM",
    "DecodeError",
    "FAMILIES",
    "FRAME_FIELDS",
    "FakeTransport",
    "FrameError",
    "FrameSet",
    "FrameSource",
    "GrpcServiceTransport",
    "LEGACY_STREAM_ALIASES",
    "MACHINE_ENV",
    "MODES",
    "ProfileError",
    "RGB_STREAMS",
    "Ros2TopicTransport",
    "STATE_CHANNELS",
    "CONTROL_STATE_CHANNELS",
    "MASTER_STATE_CHANNELS",
    "Transport",
    "TransportError",
    "TransportUnavailable",
    "build_transport",
    "camera_channel_names",
    "camera_channel_table",
    "camera_stream_keys",
    "camera_topics",
    "canonical_fields",
    "canonical_stream",
    "decode_message",
    "decoder_for",
    "default_catalog_path",
    "default_profiles_dir",
    "default_registry_path",
    "family_mode",
    "family_of",
    "is_rgb_stream",
    "normalize_frame",
    "normalize_frames",
    "rgb_views",
    "stream_bytes",
    "list_machine_profiles",
    "load_capability_catalog",
    "load_machine_profile",
    "load_registry",
    "machine_id",
    "machine_summary",
    "open_bus",
    "resolve_capabilities",
    "resolve_channels",
    "state_channel_names",
    "state_reader_keys",
    "state_table",
    "state_topics",
    "reader_topics",
    "validate_state_bindings",
    "value_equal",
]
