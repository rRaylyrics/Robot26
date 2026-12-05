"""Isaac 6.1 imports owned by RAP; the official checkout remains read-only."""
from pathlib import Path
from functools import lru_cache
import importlib.util
import os
import sys


def activate():
    path = str(Path(__file__).parent / "overlay")
    if path not in sys.path:
        sys.path.insert(0, path)


@lru_cache
def original(relative):
    """Load an unchanged base in a private namespace, never replace a live module."""
    path = Path(os.environ["ROBODOJO_ROOT"]) / relative
    name = __name__ + "._base_" + relative.replace("/", "_").replace(".", "_")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module
