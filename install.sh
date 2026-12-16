#!/usr/bin/env bash
set -Eeuo pipefail
trap 'echo "Installation fehlgeschlagen (Zeile $LINENO). Bei Startfehlern: journalctl -u pve-update-center -n 40" >&2' ERR
die() { echo "$*" >&2; exit 1; }

[[ $EUID == 0 ]] || die "Bitte als root im Management-LXC starten."
[[ ! -e /etc/pve/local && ! -x /usr/sbin/pveversion ]] || die "Bitte im Management-LXC starten, nicht auf dem Proxmox-Host."
[[ -d /run/systemd/system && -f /etc/debian_version ]] || die "Debian 12 oder neuer mit systemd erforderlich."
src=$(cd "$(dirname "$0")" && pwd)
cd "$src"
if [[ -f REVISION ]]; then
    revision=$(cat REVISION)
else
    revision=$(git rev-parse HEAD)
fi
cfg=/etc/pve-update-center
envfile=/etc/pve-update-center.env
app=/opt/pve-update-center
unit=pve-update-center.service
echo "PVE Update-Center · Version $revision · $(hostname)"
echo "[1/4] Abhängigkeiten installieren"
export DEBIAN_FRONTEND=noninteractive
apt-get update
apt-get install -y --no-install-recommends python3 openssh-client openssl iproute2 curl ca-certificates
python3 -c 'import sqlite3,sys; assert sys.version_info >= (3,10) and sqlite3.sqlite_version_info >= (3,38)'
python3 -B -m unittest -q test_center

echo "[2/4] HTTPS-Zugang einrichten"
mapfile -t ips < <(ip -4 -o addr show scope global | awk '{split($4,a,"/");print a[1]}')
(( ${#ips[@]} )) || die "Keine IPv4-Adresse gefunden."
old=""
if [[ -f $envfile ]]; then
    old=$(sed -n 's/^CENTER_IP=//p' "$envfile")
    grep -q '^CENTER_PASSWORD=.' "$envfile" || die "Passwort in $envfile fehlt."
fi
default=${ips[0]}
for addr in "${ips[@]}"; do
    echo "  $addr"
    if [[ $addr == "$old" ]]; then default=$old; fi
done
if [[ ${1:-} == --from-pve ]]; then
    addr=$default
    answer=j
else
    read -rp "IPv4-Adresse für das Dashboard [$default]: " addr
    addr=${addr:-$default}
    read -rp "Installation bzw. Aktualisierung auf $addr fortsetzen? [J/n] " answer
fi
[[ " ${ips[*]} " == *" $addr "* && $addr =~ ^[0-9.]+$ ]] || die "Bitte eine angezeigte Adresse wählen."
echo "Dashboard https://$addr:8787/ · Nur im vertrauenswürdigen Netz erreichbar machen."
[[ $answer == "" || $answer =~ ^[jJyY]$ ]] || exit 0

umask 077
password=""
if ! id pve-update >/dev/null 2>&1; then
    useradd --system --user-group --home-dir /var/lib/pve-update-center --shell /usr/sbin/nologin pve-update
fi
install -d -m 0750 -g pve-update "$cfg"
if [[ ${1:-} != --from-pve ]]; then
    read -rsp "GitHub-Lesetoken für Selbstupdates (Enter behält bisherigen Stand): " gh_token
    echo
    if [[ -n $gh_token ]]; then
        printf '%s\n' "$gh_token" > "$cfg/github.token"
        chmod 600 "$cfg/github.token"
    fi
    unset gh_token
fi
if [[ ! -f $envfile ]]; then
    password=$(openssl rand -hex 16)
    printf 'CENTER_PASSWORD=%s\n' "$password" > "$envfile"
fi
chmod 600 "$envfile"
sed -i '/^CENTER_IP=/d' "$envfile"
echo "CENTER_IP=$addr" >> "$envfile"
if [[ ! -f $cfg/id_ed25519 ]]; then
    ssh-keygen -q -t ed25519 -N '' -f "$cfg/id_ed25519"
fi
chown pve-update:pve-update "$cfg/id_ed25519"
touch "$cfg/known_hosts"
chmod 644 "$cfg/known_hosts"
if [[ ! -s $cfg/https.key || ! -s $cfg/https.crt || $old != "$addr" ]] ||
   ! openssl x509 -in "$cfg/https.crt" -checkend 2592000 -noout >/dev/null ||
   ! openssl x509 -in "$cfg/https.crt" -checkip "$addr" -noout | grep -q 'does match'; then
    openssl req -x509 -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes -days 365 \
        -subj "/CN=$addr" -addext "subjectAltName=IP:$addr" \
        -keyout "$cfg/https.key" -out "$cfg/https.crt"
fi
chgrp pve-update "$cfg"/https.{key,crt}
chmod 640 "$cfg"/https.{key,crt}

echo "[3/4] Programm und Systemdienst installieren"
install -d -m 755 "$app"
release=$(mktemp -d "$app/release-XXXXXXXX")
for file in center.py style.css test_center.py README.md; do
    install -m 644 "$file" "$release/"
done
printf '%s\n' "$revision" > "$release/REVISION"
chmod 644 "$release/REVISION"
chmod 755 "$release"
touch "$app/update.lock"
chmod 644 "$app/update.lock"
ln -sfn "$release" "$app/.next"
mv -Tf "$app/.next" "$app/current"
install -m 644 updater.py "$app/"
install -m 644 "$unit" pve-center-updater.socket pve-center-updater.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now pve-center-updater.socket
systemctl enable "$unit"
systemctl restart "$unit"

echo "[4/4] HTTPS prüfen"
url="https://$addr:8787/"
for attempt in {1..15}; do
    result=$(curl --noproxy '*' --cacert "$cfg/https.crt" --max-time 3 -fs "$url" || true)
    if [[ $result == *'action="/login"'* ]]; then break; fi
    sleep 1
done
[[ $result == *'action="/login"'* ]] || die "HTTPS-Prüfung fehlgeschlagen. Siehe journalctl -u pve-update-center"
echo "Fertig · $url · Benutzer admin"
if [[ -n ${password:-} ]]; then echo "Passwort: $password"; else echo "Bisheriges Passwort bleibt gültig."; fi
echo "Zertifikat im Browser vor der Anmeldung prüfen:"
openssl x509 -in "$cfg/https.crt" -noout -fingerprint -sha256
echo "Öffentlicher Schlüssel für die Zielcontainer:"
cat "$cfg/id_ed25519.pub"
