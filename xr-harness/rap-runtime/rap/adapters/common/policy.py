"""Typed policy seams; each backend owns its native schema, frame and encoder.

Loading a policy imports only declarative RAP code, never a vendor SDK.
"""
from dataclasses import dataclass
from importlib import import_module
from typing import Callable

PLATFORMS = ('robodojo',)


@dataclass(frozen=True)
class PolicySpec:
    motion_name: str
    execution_schema: dict
    execution_template: dict
    native_frame: Callable[[str], str]
    encode: Callable[[list, float | None, str, dict], dict]
    gripper_error: str = ''


def load_policy(platform):
    if platform not in PLATFORMS:
        raise ValueError('unsupported arm policy platform')
    return import_module(f'rap.adapters.{platform}.policy').POLICY
