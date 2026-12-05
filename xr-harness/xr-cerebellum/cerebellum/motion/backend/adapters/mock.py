"""模拟机执行适配器（CI / 无硬件）。

只构造 `MockBackend` + `MockRecordBackend`——不连任何硬件、不需要厂商容器，
是 `XR_HARNESS_MACHINE=mock` 与 CI 全量测试的实现，也是"换机器演练"里的第三种形式
（`owner: internal`）。
"""

from __future__ import annotations

__all__ = ["create_backend", "create_record_backend"]


def create_backend(**overrides: object):
    from ..mock import MockBackend  # noqa: PLC0415 - 延迟导入，避免循环

    _ = overrides
    return MockBackend()


def create_record_backend(backend=None, **_overrides: object):
    # `record_backend` 是 motion/ 下的**顶层模块**（不在 backend 包里），
    # 所以只能绝对导入——三个点会越过顶层包（真机冒烟测出来的）。
    import record_backend as record_backend_mod  # noqa: PLC0415

    _ = backend
    return record_backend_mod.MockRecordBackend()
