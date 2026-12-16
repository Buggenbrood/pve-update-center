#!/bin/sh
set -eu
[ "$(id -u)" = 0 ] || { echo "Als root im Ziel-LXC ausführen."; exit 1; }
id updates >/dev/null
cd /
if ! command -v visudo >/dev/null; then
    apt-get update
    apt-get install -y sudo
fi
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/upgrade" <<'SCRIPT'
#!/bin/sh
set -eu
cd /
export DEBIAN_FRONTEND=noninteractive
/usr/bin/apt-get -o APT::Update::Error-Mode=any update
/usr/bin/apt-get -y upgrade
SCRIPT
echo 'updates ALL=(root) NOPASSWD: /usr/local/sbin/pve-center-upgrade ""' > "$tmp/rule"
visudo -cf "$tmp/rule"
install -D -o root -g root -m 0755 "$tmp/upgrade" /usr/local/sbin/pve-center-upgrade
install -o root -g root -m 0440 "$tmp/rule" /etc/sudoers.d/pve-center-upgrade
visudo -c
runuser -u updates -- sudo -n -l /usr/local/sbin/pve-center-upgrade
