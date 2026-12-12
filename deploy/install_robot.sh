#!/bin/bash
# EX001 SDK bridge installer — run ON THE ROBOT HOST:  ssh xr@ROBOT_HOST
# Installs/refreshes the systemd --user service that keeps the bridge alive
# inside the official client container.
#
# Prerequisite: the x2robot SDK must already exist under
#   /opt/xr/runtime/ex001-sdk/{py,deps}
# (copied from the running container; see README "机器人侧").
set -euo pipefail

SDK_ROOT=/opt/xr/runtime/ex001-sdk
HERE="$(cd "$(dirname "$0")" && pwd)"
BRIDGE_SRC="$HERE/../bridge/ex001_bridge.py"

[ -d "$SDK_ROOT/py/x2robot" ] || { echo "missing $SDK_ROOT/py/x2robot — install the SDK first" >&2; exit 1; }
[ -f "$BRIDGE_SRC" ] || { echo "missing $BRIDGE_SRC" >&2; exit 1; }

install -d "$SDK_ROOT/bridge" "$SDK_ROOT/state" /home/xr/.local/bin /home/xr/.config/systemd/user
install -m 644 "$HERE/../bridge/handoff.py" "$SDK_ROOT/bridge/handoff.py"
install -m 644 "$BRIDGE_SRC" "$SDK_ROOT/bridge/ex001_bridge.py"

cat > /home/xr/.local/bin/ex001-bridge.sh <<'WRAP'
#!/bin/bash
# Run the JSONL bridge inside the official client container (host network).
set -euo pipefail
cid=$(/usr/bin/docker ps -q -f name=ex001_client-robot_client-1 | head -1)
if [ -z "$cid" ]; then
  echo "ex001 client container is not running" >&2
  exit 1
fi
exec /usr/bin/docker exec -i "$cid" /bin/bash -lc \
  'source /opt/xr/setup.bash >/dev/null 2>&1; exec /usr/bin/python3 /opt/xr/runtime/ex001-sdk/bridge/ex001_bridge.py --listen 127.0.0.1:5810'
WRAP
chmod +x /home/xr/.local/bin/ex001-bridge.sh

cat > /home/xr/.config/systemd/user/ex001-bridge.service <<'UNIT'
[Unit]
Description=EX001 SDK bridge (x2robot SDK Server, inside client container)
After=docker.service
Wants=docker.service

[Service]
Type=simple
Environment=PATH=/usr/local/bin:/usr/bin:/bin
ExecStart=/home/xr/.local/bin/ex001-bridge.sh
Restart=always
RestartSec=3
StandardOutput=append:/home/xr/.local/share/ex001-sdk/state/service.log
StandardError=append:/home/xr/.local/share/ex001-sdk/state/service.log

[Install]
WantedBy=default.target
UNIT

export XDG_RUNTIME_DIR=/run/user/1000
systemctl --user daemon-reload
pkill -f "ex001_bridge.py --listen" 2>/dev/null || true
sleep 1
systemctl --user enable --now ex001-bridge.service
sleep 2
systemctl --user --no-pager status ex001-bridge.service | head -5
ss -ltn | grep 5810 || echo "WARNING: nothing listening on 5810"
