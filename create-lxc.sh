#!/usr/bin/env bash
set -Eeuo pipefail

fail() { echo "$*" >&2; exit 1; }
ask() {
    local value
    read -rp "$1 [$2]: " value
    printf '%s' "${value:-$2}"
}
choose() {
    local label=$1 preferred=$2 choice item
    shift 2
    (( $# )) || fail "Keine Auswahl für $label verfügbar."
    echo "$label verfügbar: $*" >&2
    local default=$1
    for item; do
        if [[ $item == "$preferred" ]]; then default=$item; fi
    done
    choice=$(ask "$label" "$default")
    for item; do
        if [[ $item == "$choice" ]]; then printf '%s' "$choice"; return; fi
    done
    fail "Ungültige Auswahl für $label."
}

[[ $EUID == 0 && -d /etc/pve/local ]] || fail "Als root in der Proxmox-Host-Shell ausführen."
for cmd in pveam pct pvesm pvesh git ip; do
    command -v "$cmd" >/dev/null || fail "$cmd fehlt."
done
cd "$(dirname "$0")"
revision=$(git rev-parse HEAD)
files=(updater.py pve-center-updater.socket pve-center-updater.service install.sh center.py style.css README.md test_center.py pve-update-center.service)
for file in "${files[@]}"; do [[ -s $file ]] || fail "$file fehlt."; done

echo "PVE Update-Center · Neuer Management-LXC · $revision"
next=$(pvesh get /cluster/nextid)
ct=$(ask "Freie Container-ID" "$next")
[[ $ct =~ ^[1-9][0-9]{2,8}$ ]] || fail "Ungültige ID."
pvesh get /cluster/nextid --vmid "$ct" >/dev/null || fail "ID nicht verfügbar."
name=$(ask "Hostname" pve-update-center)
[[ $name =~ ^[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?$ ]] || fail "Ungültiger Hostname."
mapfile -t roots < <(pvesm status --content rootdir | awk '$3=="active"{print $1}')
mapfile -t caches < <(pvesm status --content vztmpl | awk '$3=="active"{print $1}')
mapfile -t bridges < <(ip -o link show type bridge | awk -F': ' '{print $2}')
root=$(choose "Container-Speicher" local-lvm "${roots[@]}")
cache=$(choose "Template-Speicher" local "${caches[@]}")
bridge=$(choose "Linux-Bridge" vmbr0 "${bridges[@]}")
address=$(ask "IPv4 mit Präfix (z.B. 192.168.1.80/24) oder dhcp" dhcp)
net="name=eth0,bridge=$bridge,ip=$address"
if [[ $address != dhcp ]]; then
    [[ $address =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}/[0-9]{1,2}$ ]] || fail "IPv4/CIDR erwartet."
    read -rp "IPv4-Gateway: " gateway
    [[ $gateway =~ ^([0-9]{1,3}\.){3}[0-9]{1,3}$ ]] || fail "IPv4-Gateway erwartet."
    net+=",gw=$gateway"
fi
echo "CT $ct · $name · unprivilegiert · Autostart · 1 CPU · 1 GiB RAM · 8 GiB auf $root"
echo "Debian 12 · Template auf $cache · $net · HTTPS-Port 8787"
echo "Bei DHCP bitte eine feste Zuordnung einrichten. Zugriff auf das Verwaltungsnetz beschränken."
read -rp "Container erstellen und Update-Center installieren? [j/N] " answer
[[ $answer =~ ^[jJyY]$ ]] || exit 0

while true; do
    read -rsp "Root-Passwort für den neuen LXC (mindestens 12 Zeichen): " rootpw
    echo
    read -rsp "Root-Passwort wiederholen: " repeat
    echo
    if [[ ${#rootpw} -ge 12 && $rootpw == "$repeat" ]]; then break; fi
    echo "Zu kurz oder nicht identisch. Bitte erneut eingeben."
done
unset repeat
read -rsp "GitHub-Lesetoken für spätere Selbstupdates (Enter zum Überspringen): " gh_token
echo

echo "[1/3] Debian-Template vorbereiten"
pveam update
pattern='^debian-12-standard_.*_amd64.tar.(zst|xz|gz)$'
template=$(pveam available --section system | awk -v re="$pattern" '$2 ~ re {print $2}' | sort -V | tail -1)
[[ -n $template ]] || fail "Debian-12-Standardtemplate nicht verfügbar."
volume="$cache:vztmpl/$template"
existing=$(pveam list "$cache")
if ! awk -v vol="$volume" '$1==vol{ok=1} END{exit !ok}' <<< "$existing"; then
    pveam download "$cache" "$template"
fi

echo "[2/3] LXC erstellen und starten"
pct create "$ct" "$volume" --hostname "$name" --unprivileged 1 --onboot 1 \
    --cores 1 --memory 1024 --swap 512 --rootfs "$root:8" --net0 "$net"
trap 'if (( $? != 0 )); then echo "CT $ct bleibt erhalten. Status mit pct status $ct prüfen. Für die manuelle Installation pct enter $ct verwenden." >&2; fi' EXIT
pct start "$ct"
printf 'root:%s\n' "$rootpw" | pct exec "$ct" -- chpasswd
unset rootpw
ready=no
for attempt in {1..60}; do
    if pct exec "$ct" -- sh -c 'test -d /run/systemd/system && ip -4 -o addr show dev eth0 scope global | grep -q "inet " && ip -4 route show default | grep -q default' 2>/dev/null; then
        ready=yes
        break
    fi
    sleep 2
done
[[ $ready == yes ]] || fail "Kein IPv4-Netz mit Standardroute nach 120 Sekunden."

if [[ -n $gh_token ]]; then
    printf '%s\n' "$gh_token" | pct exec "$ct" -- sh -ec 'umask 077; mkdir -p /etc/pve-update-center; cat > /etc/pve-update-center/github.token; test -s /etc/pve-update-center/github.token'
fi
unset gh_token

echo "[3/3] Update-Center in CT $ct installieren"
stage=/root/pve-update-setup
pct exec "$ct" -- mkdir -m 700 "$stage"
for file in "${files[@]}"; do
    pct push "$ct" "$file" "$stage/$file"
done
pct exec "$ct" -- sh -c 'echo "$1" > "$2/REVISION"' sh "$revision" "$stage"
pct exec "$ct" -- bash "$stage/install.sh" --from-pve
echo "CT $ct eingerichtet. Verwaltung über pct enter $ct."
