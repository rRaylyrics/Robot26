"""Configuration loading for the cerebellum robot MCP bridge."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml


DEFAULT_PORTS = {
    "sam3": 50051,
    "object_pose": 50052,
    "grasp": 50053,
    "motion": 50055,
}


@dataclass(frozen=True)
class McpConfig:
    """Resolved addresses and local MCP runtime settings."""

    sam3_address: str
    pose_address: str
    grasp_address: str
    robot_address: str
    vlm_base_url: str = "https://api.openai.com/v1"
    vlm_api_key: str = ""
    vlm_model: str = ""
    vlm_chat_template_kwargs: Mapping[str, Any] = field(default_factory=dict)
    plan_base_url: str = ""
    plan_api_key: str = ""
    plan_model: str = ""
    plan_timeout_s: float = 120.0
    plan_allowed_image_roots: tuple[Path, ...] = ()
    plan_max_concurrency: int = 1
    plan_max_pending: int = 4
    plan_log_input_images: bool = False
    plan_log_image_dir: Path = Path("/tmp/cerebellum_robot/plan_query_inputs")
    vla_uri: str = ""
    timeout_s: float = 5.0
    motion_timeout_s: float = 120.0
    artifact_dir: Path = Path("/tmp/cerebellum_robot")
    log_path: Path = Path("/tmp/cerebellum_robot/mcp_calls.jsonl")
    policy_dir: Path | None = None
    transport: str = "stdio"
    http_host: str = "127.0.0.1"
    http_port: int = 8000
    source: Path | None = None


def _mapping(value: Any) -> Mapping[str, Any]:
    return value if isinstance(value, Mapping) else {}


def _boolean(value: Any, *, default: bool = False) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    normalized = str(value).strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"invalid boolean value: {value!r}")


def _address(
    env_name: str,
    configured: Any,
    host: str,
    port: int,
) -> str:
    return str(os.environ.get(env_name) or configured or f"{host}:{port}")


def load_config(path: str | Path | None = None) -> McpConfig:
    """Load the deployment YAML with environment-variable overrides.

    Resolution order is environment > YAML > localhost defaults. The VLM API
    key is read only from the environment variable named by YAML.
    """
    requested = path or os.environ.get("CEREBELLUM_ROBOT_CONFIG")
    source = Path(requested).expanduser().resolve() if requested else None
    document: Mapping[str, Any] = {}
    if source is not None:
        if not source.is_file():
            raise FileNotFoundError(f"toolset config does not exist: {source}")
        loaded = yaml.safe_load(source.read_text(encoding="utf-8")) or {}
        if not isinstance(loaded, Mapping):
            raise ValueError("toolset YAML root must be a mapping")
        document = loaded

    server = _mapping(document.get("server"))
    client = _mapping(document.get("client"))
    services = _mapping(document.get("services")) or _mapping(
        client.get("services")
    )
    mcp = _mapping(document.get("mcp"))
    vlm_service = _mapping(services.get("vlm"))
    plan_service = _mapping(services.get("plan")) or _mapping(
        services.get("wallx_vlm")
    )
    vla_service = _mapping(services.get("vla"))

    host = str(
        os.environ.get("CEREBELLUM_ROBOT_HOST")
        or client.get("host")
        or server.get("host")
        or "localhost"
    )
    vlm_api_key_env = str(
        vlm_service.get("api_key_env") or "OPENAI_API_KEY"
    )
    plan_api_key_env = str(
        plan_service.get("api_key_env") or "WALLX_VLM_API_KEY"
    )

    artifact_dir = Path(
        os.environ.get(
            "CEREBELLUM_ROBOT_ARTIFACT_DIR",
            str(mcp.get("artifact_dir") or "/tmp/cerebellum_robot"),
        )
    ).expanduser()
    log_path = Path(
        os.environ.get(
            "CEREBELLUM_ROBOT_SERVER_LOG_PATH",
            str(mcp.get("log_path") or artifact_dir / "mcp_calls.jsonl"),
        )
    ).expanduser()
    configured_plan_roots = plan_service.get("allowed_image_roots") or ()
    if isinstance(configured_plan_roots, str):
        configured_plan_roots = [configured_plan_roots]
    environment_plan_roots = os.environ.get("WALLX_VLM_ALLOWED_IMAGE_ROOTS")
    raw_plan_roots = (
        environment_plan_roots.split(os.pathsep)
        if environment_plan_roots is not None
        else configured_plan_roots
    )
    plan_allowed_image_roots = tuple(
        Path(value).expanduser().resolve()
        for value in raw_plan_roots
        if str(value).strip()
    )
    plan_log_input_images = _boolean(
        os.environ.get("WALLX_VLM_LOG_INPUT_IMAGES")
        if "WALLX_VLM_LOG_INPUT_IMAGES" in os.environ
        else plan_service.get("log_input_images"),
        default=False,
    )
    plan_log_image_dir = Path(
        os.environ.get("WALLX_VLM_LOG_IMAGE_DIR")
        or plan_service.get("log_image_dir")
        or artifact_dir / "plan_query_inputs"
    ).expanduser()
    configured_policy_dir = (
        os.environ.get("CEREBELLUM_ROBOT_POLICY_DIR")
        or mcp.get("policy_dir")
        or ""
    )
    policy_dir: Path | None = None
    if str(configured_policy_dir).strip():
        policy_dir = Path(str(configured_policy_dir)).expanduser()
        if not policy_dir.is_absolute() and source is not None:
            policy_dir = source.parent / policy_dir
        policy_dir = policy_dir.resolve()

    return McpConfig(
        sam3_address=_address(
            "SAM3_GRPC_ADDR", services.get("sam3"), host, DEFAULT_PORTS["sam3"]
        ),
        pose_address=_address(
            "OBJECT_POSE_GRPC_ADDR",
            services.get("object_pose") or services.get("pose"),
            host,
            DEFAULT_PORTS["object_pose"],
        ),
        grasp_address=_address(
            "GRASP_GRPC_ADDR", services.get("grasp"), host, DEFAULT_PORTS["grasp"]
        ),
        robot_address=_address(
            "CEREBELLUM_MOTION_ADDR",
            # services 键的三种历史写法都要认：现行部署用 `motion`
            # (robot/robot.yaml:23)，老 YAML 写过 `robot` / `robocontrol`。
            # 只认一种的后果不是报错而是**静默回落 localhost:50055**——真机上
            # 恰好同机可用，换机或改端口就会指向空气（2026-09-17 修）。
            services.get("motion")
            or services.get("robot")
            or services.get("robocontrol"),
            host,
            DEFAULT_PORTS["motion"],
        ),
        vlm_base_url=str(
            os.environ.get("OPENAI_BASE_URL")
            or vlm_service.get("base_url")
            or (
                services.get("vlm")
                if isinstance(services.get("vlm"), str)
                else ""
            )
            or "https://api.openai.com/v1"
        ),
        vlm_api_key=os.environ.get(vlm_api_key_env, ""),
        vlm_model=str(
            os.environ.get("CEREBELLUM_ROBOT_VLM_MODEL")
            or vlm_service.get("model")
            or ""
        ),
        vlm_chat_template_kwargs=dict(
            _mapping(vlm_service.get("chat_template_kwargs"))
        ),
        plan_base_url=str(
            os.environ.get("WALLX_VLM_BASE_URL")
            or plan_service.get("base_url")
            or ""
        ),
        plan_api_key=os.environ.get(plan_api_key_env, ""),
        plan_model=str(
            os.environ.get("WALLX_VLM_MODEL")
            or plan_service.get("model")
            or ""
        ),
        plan_timeout_s=float(
            os.environ.get("WALLX_VLM_TIMEOUT_SECONDS")
            or plan_service.get("timeout_s")
            or 120.0
        ),
        plan_allowed_image_roots=plan_allowed_image_roots,
        plan_max_concurrency=int(
            os.environ.get("WALLX_VLM_MAX_CONCURRENCY")
            or plan_service.get("max_concurrency")
            or 1
        ),
        plan_max_pending=int(
            os.environ.get("WALLX_VLM_MAX_PENDING")
            or plan_service.get("max_pending")
            or 4
        ),
        plan_log_input_images=plan_log_input_images,
        plan_log_image_dir=plan_log_image_dir,
        vla_uri=str(
            os.environ.get("VLA_WS_URI")
            or vla_service.get("websocket_uri")
            or (
                services.get("vla")
                if isinstance(services.get("vla"), str)
                else ""
            )
        ),
        timeout_s=float(os.environ.get("CEREBELLUM_ROBOT_TIMEOUT_S", "5")),
        motion_timeout_s=float(
            os.environ.get("CEREBELLUM_ROBOT_MOTION_TIMEOUT_S", "120")
        ),
        artifact_dir=artifact_dir,
        log_path=log_path,
        policy_dir=policy_dir,
        transport=str(
            os.environ.get("CEREBELLUM_ROBOT_SERVER_TRANSPORT")
            or mcp.get("transport")
            or "stdio"
        ),
        http_host=str(
            os.environ.get("CEREBELLUM_ROBOT_SERVER_HOST")
            or mcp.get("host")
            or "127.0.0.1"
        ),
        http_port=int(
            os.environ.get("CEREBELLUM_ROBOT_SERVER_PORT")
            or mcp.get("port")
            or 8000
        ),
        source=source,
    )
