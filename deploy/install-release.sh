#!/usr/bin/env bash
# Run as root on the target after copying the wheel, requirements and deploy/ into STAGING.
set -euo pipefail
umask 077
staging=${1:?usage: install-release.sh STAGING VERSION}
release_version=${2:?version required}
case "$release_version" in *[!a-zA-Z0-9._-]*|'') exit 2;; esac
release_root=/srv/agent-market
release="$release_root/releases/$release_version"
if [ -e "$release/.installed" ]; then
  echo "Release already installed; choose a new release identifier." >&2
  exit 1
fi
if ! id agent-market >/dev/null 2>&1; then
  useradd --system --home-dir /var/lib/agent-market --shell /usr/sbin/nologin agent-market
fi
install -d -m 755 "$release_root" "$release_root/releases" "$release"
install -d -m 750 -o agent-market -g agent-market /var/lib/agent-market
install -d -m 750 -o root -g agent-market /etc/agent-market
python3 -m venv "$release/.venv"
"$release/.venv/bin/pip" install --no-cache-dir --require-hashes -r "$staging/requirements.txt"
"$release/.venv/bin/pip" install --no-cache-dir --no-deps "$staging"/*.whl
# Runtime reads immutable code; only the state directory is writable by its service account.
chmod -R a+rX "$release"
if [ ! -e /etc/agent-market/server.env ]; then
  install -m 640 -o root -g agent-market "$staging/deploy/server.env.example" /etc/agent-market/server.env
fi
if [ ! -e /var/lib/agent-market/admin.keys.json ]; then
  runuser -u agent-market -- env AGENT_MARKET_DB=/var/lib/agent-market/market.db \
    "$release/.venv/bin/agent-market" init --name 'Agent Market administrator' \
    --key-file /var/lib/agent-market/admin.keys.json
fi
runuser -u agent-market -- env AGENT_MARKET_DB=/var/lib/agent-market/market.db \
  "$release/.venv/bin/agent-market" provision --key-file /var/lib/agent-market/admin.keys.json \
  --output /var/lib/agent-market/service.keys.json
if [ -L "$release_root/current" ]; then
  readlink "$release_root/current" > "$release_root/previous-release"
fi
ln -s "$release" "$release_root/current.next"
mv -Tf "$release_root/current.next" "$release_root/current"
install -m 644 "$staging"/deploy/systemd/agent-market-*.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable agent-market-api agent-market-operator agent-market-sweeper
systemctl restart agent-market-api agent-market-operator agent-market-sweeper
"$release/.venv/bin/python" - <<'PY'
import time, urllib.request
for attempt in range(30):
    try:
        with urllib.request.urlopen('http://127.0.0.1:18970/health', timeout=3) as response:
            if response.status == 200:
                print('Backend health passed.')
                break
    except OSError:
        time.sleep(1)
else:
    raise SystemExit('Backend health failed; inspect systemd logs before exposing the route.')
PY
touch "$release/.installed"
echo 'Installed Agent Market API, verification provider, and deadline sweeper.'
