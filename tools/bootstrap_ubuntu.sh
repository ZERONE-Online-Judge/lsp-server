#!/usr/bin/env bash
# First installation on a fresh, dedicated Ubuntu Server 24.04 LSP VM.
set -euo pipefail

if [[ ${EUID} -ne 0 || $# -lt 2 || $# -gt 3 ]]; then
  echo 'Usage: sudo bash bootstrap_ubuntu.sh RUNSC_FILE DEPLOY_USER [--enable-deploy-sudo]' >&2
  exit 2
fi
runsc_file=$1
deploy_user=$2
enable_sudo=${3:-}
tools_dir=$(cd -- "$(dirname -- "$0")" && pwd -P)
companions_dir=${RUNSC_COMPANION_DIR:-$(dirname -- "$runsc_file")/gvisor-bin}
[[ -z "$enable_sudo" || "$enable_sudo" == --enable-deploy-sudo ]]
[[ "$deploy_user" =~ ^[a-z_][a-z0-9_-]*$ ]]
id "$deploy_user" >/dev/null
python3 - <<'PY'
from pathlib import Path
values = dict(line.split('=', 1) for line in Path('/etc/os-release').read_text().splitlines() if '=' in line)
assert values.get('ID', '').strip('"') == 'ubuntu'
assert values.get('VERSION_ID', '').strip('"') == '24.04'
assert not Path('/etc/docker/daemon.json').exists(), 'Existing Docker configuration requires an explicit upgrade plan'
assert not Path('/usr/sbin/policy-rc.d').exists(), 'Existing service-start policy must be reviewed first'
PY
if command -v docker >/dev/null; then
  echo 'Docker already exists; this fresh-install helper does not upgrade it.' >&2
  exit 2
fi
[[ -f "$runsc_file" && ! -L "$runsc_file" ]]
expected_runsc=2eb94b58769293ce5041beecf4cbc14b173604371bfaac7cb3f3a84a28e44248
printf '%s  %s\n' "$expected_runsc" "$runsc_file" | sha256sum --check --status
[[ ! -e /usr/local/bin/runsc ]]
[[ ! -e /usr/local/bin/gvisor-bin && ! -L /usr/local/bin/gvisor-bin ]]
# --version alone does not prove the executable's required sidecars exist.
# Validate the entire supplied bundle before apt or service changes.
python3 "$tools_dir/runtime_files.py" --check-source "$runsc_file" "$companions_dir"

printf '#!/bin/sh\nexit 101\n' > /usr/sbin/policy-rc.d
chmod 755 /usr/sbin/policy-rc.d
export DEBIAN_FRONTEND=noninteractive NEEDRESTART_MODE=l
apt-get update
apt-get install -y --no-install-recommends --no-remove \
  docker.io=29.1.3-0ubuntu3~24.04.2 \
  docker-compose-v2=2.40.3+ds1-0ubuntu1~24.04.1 \
  docker-buildx=0.30.1-0ubuntu1~24.04.1 \
  qemu-guest-agent ca-certificates python3-venv

python3 "$tools_dir/runtime_files.py" --install-source "$runsc_file" "$companions_dir"
printf '%s  %s\n' "$expected_runsc" /usr/local/bin/runsc | sha256sum --check --status
/usr/local/bin/runsc --version | grep -F 'release-20260921.0' >/dev/null
install -d -o root -g root -m 0755 /etc/docker
python3 - <<'PY'
import json, os
from pathlib import Path
config = {'exec-opts': ['native.cgroupdriver=systemd'],
          'runtimes': {'runsc': {'path': '/usr/local/bin/runsc',
                                  'runtimeArgs': ['--platform=systrap', '--systemd-cgroup']}},
          'default-runtime': 'runc', 'log-driver': 'local',
          'log-opts': {'max-size': '10m', 'max-file': '2'}, 'live-restore': True}
p = Path('/etc/docker/daemon.json')
with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644), 'w') as f:
    json.dump(config, f, indent=2); f.write('\n'); f.flush(); os.fsync(f.fileno())
PY
dockerd --validate --config-file /etc/docker/daemon.json
apt-mark hold docker.io docker-compose-v2 docker-buildx
usermod -aG docker "$deploy_user"
install -d -o "$deploy_user" -g "$deploy_user" -m 0750 /opt/zoj-lsp /etc/zoj-lsp
if [[ "$enable_sudo" == --enable-deploy-sudo ]]; then
  # Explicit opt-in: allow the deployment key to run root validation/deployment code on this dedicated VM.
  rule=$(mktemp)
  trap 'rm -f "$rule"' EXIT
  printf '%s ALL=(root) NOPASSWD: /usr/bin/python3 -s -B -\n' "$deploy_user" > "$rule"
  chmod 440 "$rule"
  visudo -cf "$rule"
  install -o root -g root -m 0440 "$rule" /etc/sudoers.d/zoj-lsp-deploy
  rm -f "$rule"
  trap - EXIT
fi
[[ "$(cat /usr/sbin/policy-rc.d)" == $'#!/bin/sh\nexit 101' ]]
rm /usr/sbin/policy-rc.d
systemctl enable --now containerd docker.socket docker.service
if [[ "$(systemctl show -p UnitFileState --value qemu-guest-agent)" != static ]]; then
  systemctl enable qemu-guest-agent
fi
if [[ -e /dev/virtio-ports/org.qemu.guest_agent.0 ]]; then
  systemctl start qemu-guest-agent
fi
docker compose version --short
docker buildx version
printf 'LSP host packages installed. Application activation and runtime qualification are still pending.\n'
