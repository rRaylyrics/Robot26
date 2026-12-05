"""Keep platform deployment on the XR Harness entry point."""

from pathlib import Path

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]
COMPONENT_ROOT = CEREBELLUM_ROOT.parent
REPO_ROOT = COMPONENT_ROOT.parent


def test_platform_has_no_separate_deployment_entrypoints():
    assert (REPO_ROOT / "xr-harness").is_file()
    assert (REPO_ROOT / "deploy/stack.py").is_file()
    for relative in (
        "cerebellum/compose.simple-cerebellum.yaml",
        "cerebellum/compose.client-web.yaml",
        "cerebellum/Dockerfile",
        "cerebellum/Dockerfile.client",
        "cerebellum/Dockerfile.platform",
        "cerebellum/provision.sh",
        "cerebellum/start.sh",
        "cerebellum/scripts/start-platform.sh",
        "cerebellum/sync_web_dist.sh",
        "cerebellum/deploy/provision.sh",
        "cerebellum/deploy/start.sh",
        "cerebellum/deploy/sync_web_dist.sh",
        "cerebellum/motion/start_server.sh",
        "web/Dockerfile",
    ):
        path = COMPONENT_ROOT / relative
        assert not path.exists() and not path.is_symlink(), relative


def test_historical_upload_config_stays_out_of_the_device_build_context():
    relative = "cerebellum/deploy/standard_bag.default.json"
    assert not (COMPONENT_ROOT / relative).exists()
    ignored = (COMPONENT_ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert relative in ignored.splitlines()
