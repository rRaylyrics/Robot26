"""Check that the XR Harness checkout includes the platform's runtime data."""

import sys
from pathlib import Path

CEREBELLUM_ROOT = Path(__file__).resolve().parents[2]

if str(CEREBELLUM_ROOT) not in sys.path:
    sys.path.insert(0, str(CEREBELLUM_ROOT))


def test_registry_and_machine_profiles_resolve_from_the_checkout():
    from bindings import registry

    registry_path = registry.default_registry_path()
    assert registry_path == CEREBELLUM_ROOT / "system0_registry.yaml"
    assert registry_path.is_file()

    profiles_dir = registry.default_profiles_dir()
    assert profiles_dir == CEREBELLUM_ROOT / "machine_profiles"
    assert (profiles_dir / "capabilities.yaml").is_file()
    assert (profiles_dir / "desktop/profile.yaml").is_file()


def test_mcp_toolset_includes_code_and_manifest():
    package = CEREBELLUM_ROOT / "plugins/mcp_toolsets"
    assert (package / "__init__.py").is_file()
    assert (package / "_contrib/demo_readonly.py").is_file()
    assert (package / "demo.readonly/manifest.json").is_file()
