#!/usr/bin/env bash
# Exercise the wizard with command doubles, never call a real PVE host.
set -euo pipefail
cd "$(dirname "$0")"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp updater.py pve-center-updater.* install.sh center.py style.css README.md test_center.py pve-update-center.service "$tmp/"
sed '/^\[\[ \$EUID/c for tool in pct pveam pvesh pvesm ip git; do declare -F "$tool" >/dev/null || exit 99; done' create-lxc.sh > "$tmp/create-lxc.sh"
cd "$tmp"
git(){ echo abcdef; }
ip(){ echo "3: vmbr0: <BROADCAST>"; }
pvesh(){
    if [[ ${4:-} == 111 ]]; then return 1; fi
    echo 105
}
pvesm(){
    if [[ $3 == rootdir ]]; then echo "local-lvm lvmthin active"; else echo "local dir active"; fi
}
pveam(){
    case $1 in
        available) echo "system debian-12-standard_12.9-1_amd64.tar.zst";;
        list) echo "NAME SIZE";;
        download) echo "$*" >> calls;;
        update) return 0;;
        *) return 1;;
    esac
}
pct(){
    echo "$*" >> calls
    if [[ ${4:-} == chpasswd ]]; then
        read -r line
        [[ $line == root:test-password-123 ]]
    elif [[ $* == *github.token* ]]; then
        read -r line
        [[ $line == example-token ]]
    fi
}
export -f git ip pvesh pvesm pveam pct
if printf '111\n' | bash create-lxc.sh; then exit 1; fi
printf '\n\n\n\n\n\nn\n' | bash create-lxc.sh
[[ ! -e calls ]]
printf '\n\n\n\n\n\nj\ntest-password-123\ntest-password-123\nexample-token\n' | bash create-lxc.sh
grep -q '^download local debian-12-standard' calls
grep -q '^create 105 .*--unprivileged 1 .*--rootfs local-lvm:8 .*bridge=vmbr0,ip=dhcp' calls
grep -q '^exec 105 -- bash /root/pve-update-setup/install.sh --from-pve' calls
printf '110\nmy-lxc\n\n\n\n192.168.1.80/24\n192.168.1.1\nj\ntest-password-123\ntest-password-123\nexample-token\n' | bash create-lxc.sh
grep -q '^create 110 .*ip=192.168.1.80/24,gw=192.168.1.1' calls
grep -q '^exec 105 -- chpasswd' calls
if grep -Eq 'test-password-123|example-token' calls; then exit 1; fi
echo "Host wizard OK"
