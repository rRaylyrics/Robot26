"""Model sources, endpoint connections and device-specific binding variants.

These are distinct identities: a different frame/gripper profile does not create
a new model source or a new upstream model service.
"""
from collections import OrderedDict
import re

WALL_TRANSPORTS={"harrix-msgpack","wallx-unified","wallx-public-v2"}


def source_id(option):
    family=str(option.get("model_family") or "").strip().lower().replace(" ","").replace("_","").replace("-","")
    if family in {"wall","wallx"}:return "wall-x"
    if family=="wam":return "wam"
    if family and family not in {"自定义","custom"}:return str(option["model_family"]).lower().replace(" ","-")
    if option.get("transport","harrix-msgpack") in WALL_TRANSPORTS:return "wall-x"
    if str(option.get("transport","")).startswith("openpi"):return "openpi"
    return str(option.get("model_family") or option["id"]).lower().replace(" ","-")


def same_connection(left,right):
    uri=str(left.get("uri") or "").strip()
    return bool(uri) and source_id(left)==source_id(right) and uri==str(right.get("uri") or "").strip()


def connection_label(option):
    label=option["label"]
    if source_id(option)=="wall-x" and re.search(r"^2606\b|^wall\s*x\s*api$",label,re.I):
        return "WALL X API" if option.get("transport")=="wallx-public-v2" else "WALL X 自有服务"
    return label


def catalog(options):
    groups=OrderedDict()
    for option in options:
        key=source_id(option)
        group=groups.setdefault(key,dict(id=key,label={"wall-x":"WALL X","openpi":"OpenPI","wam":"WAM"}.get(key,option.get("model_family") or option["label"]),connections=[],variants=[]))
        connection=next((c for c in group["connections"] if c["uri"]==option["uri"]),None)
        if connection is None:
            connection=dict(id=option["id"],uri=option["uri"],label=connection_label(option),variants=[])
            group["connections"].append(connection)
        connection["variants"].append(option)
        group["variants"].append(option)
    return list(groups.values())
