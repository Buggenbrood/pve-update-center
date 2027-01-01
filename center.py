import base64
import hashlib
import fcntl
import json
import socket
from http.cookies import CookieError, SimpleCookie
import os
import re
import secrets
import shlex
import signal
import ssl
import sqlite3
import subprocess
import threading
import time
import traceback
from datetime import datetime
from html import escape
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

DB = Path("center.sqlite")
SSH = "/usr/bin/ssh"
TOKEN = secrets.token_hex(32)
HOST = os.getenv("CENTER_IP", "127.0.0.1")
PORT = 8787
wake = threading.Event()


def connect():
    db = sqlite3.connect(DB, timeout=10, isolation_level=None)
    db.row_factory = sqlite3.Row
    return db


def initialize(db):
    db.executescript("""
    PRAGMA journal_mode=WAL;
    CREATE TABLE IF NOT EXISTS services(
      id INTEGER PRIMARY KEY, name TEXT UNIQUE, ct INTEGER, command TEXT,
      hours INTEGER, due INTEGER);
    CREATE TABLE IF NOT EXISTS runs(
      id INTEGER PRIMARY KEY, service INTEGER, command TEXT, started INTEGER,
      finished INTEGER, status TEXT, code INTEGER, output TEXT DEFAULT '');
    CREATE INDEX IF NOT EXISTS history ON runs(service,id);
    CREATE UNIQUE INDEX IF NOT EXISTS busy ON runs(service) WHERE finished IS NULL;
    UPDATE runs SET status='Abgebrochen', finished=unixepoch()
      WHERE finished IS NULL AND status='Läuft';
    """)


    if "target" not in {row["name"] for row in db.execute("PRAGMA table_info(services)")}:
        db.executescript("""
        BEGIN IMMEDIATE;
        ALTER TABLE services ADD COLUMN target TEXT DEFAULT '';
        ALTER TABLE services ADD COLUMN port INTEGER DEFAULT 22;
        ALTER TABLE runs ADD COLUMN target TEXT DEFAULT '';
        ALTER TABLE runs ADD COLUMN port INTEGER DEFAULT 22;
        UPDATE services SET hours=0,due=NULL;
        UPDATE runs SET status='Abgebrochen',finished=unixepoch() WHERE finished IS NULL;
        COMMIT;
        """)


APT_RUN = """/usr/bin/apt-get -o APT::Update::Error-Mode=any update
/usr/bin/apt-get -y upgrade"""

COMMUNITY_RUN = """set -eu
cd /root
export HOME=/root PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PHS_SILENT=1 DEBIAN_FRONTEND=noninteractive TERM=dumb
if [ ! -x /usr/bin/update ]; then
    echo "Community Scripts unavailable. /usr/bin/update is not executable." >&2
    exit 127
fi
if [ -x /usr/bin/apt-get ]; then
    echo "Updating target OS packages"
""" + APT_RUN + """
else
    echo "No apt-get on target. Skipping OS package upgrades."
fi
echo "Running Community Scripts"
exec /usr/bin/update"""

COMMUNITY_HELPER = "/usr/local/sbin/pve-center-community"
COMMUNITY_SETUP = """sh <<'SETUP'
set -eu
[ "$(id -u)" = 0 ] || { echo "Run as root on the target LXC."; exit 1; }
id updates >/dev/null
[ -x /usr/bin/update ] || { echo "Community Scripts missing: /usr/bin/update"; exit 1; }
cd /
if ! command -v visudo >/dev/null; then
    apt-get update
    apt-get install -y sudo
fi
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/helper" <<'SCRIPT'
#!/bin/sh
""" + COMMUNITY_RUN + """
SCRIPT
echo 'updates ALL=(root) NOPASSWD: /usr/local/sbin/pve-center-community ""' > "$tmp/rule"
visudo -cf "$tmp/rule"
install -D -o root -g root -m 0755 "$tmp/helper" /usr/local/sbin/pve-center-community
install -o root -g root -m 0440 "$tmp/rule" /etc/sudoers.d/pve-center-community
visudo -c
runuser -u updates -- sudo -n -l /usr/local/sbin/pve-center-community
SETUP"""


def remote_command(job):
    if job["command"].strip() != "update":
        return job["command"]
    if job["target"].startswith("root@"):
        return COMMUNITY_RUN
    return (f'if [ ! -x {COMMUNITY_HELPER} ]; then '
            'echo "Community Scripts helper missing. See step 7 of the guide." >&2; '
            f'exit 127; fi; exec sudo -n {COMMUNITY_HELPER}')


def ssh_args(job):
    return [SSH, "-F", "/dev/null", "-T", "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes", "-oUserKnownHostsFile=/etc/pve-update-center/known_hosts",
            "-oGlobalKnownHostsFile=/dev/null", "-oIdentitiesOnly=yes", "-oConnectTimeout=15",
            "-i", "/etc/pve-update-center/id_ed25519", "-p", str(job["port"]),
            "--", job["target"], remote_command(job)]


def change(db, form):
    db.execute("BEGIN IMMEDIATE")
    try:
        action = form["action"]
        if action in ("add", "edit"):
            name = form["name"].strip()
            method = form.get("method", "custom")
            if method == "custom":
                cmd = form.get("command", "").strip()
            elif method in PRESETS:
                cmd = PRESETS[method][1]
            else:
                raise ValueError
            ct, hours = int(form["ct"]), int(form["hours"])
            target, port = form["target"].strip(), int(form["port"])
            if not (re.fullmatch(r"[a-zA-Z_][a-zA-Z0-9_-]{0,31}@[a-zA-Z0-9][a-zA-Z0-9.:-]{0,252}", target)
                    and 1 <= port <= 65535
                    and 100 <= ct <= 999999999 and 0 <= hours <= 8760
                    and 0 < len(name) <= 80 and 0 < len(cmd) <= 4096
                    and "\0" not in cmd):
                raise ValueError
            due = int(time.time()) + hours * 3600 if hours else None
            if action == "add":
                db.execute("INSERT INTO services VALUES(NULL,?,?,?,?,?,?,?)",
                           (name, ct, cmd, hours, due, target, port))
            else:
                db.execute("""UPDATE services SET name=?,command=?,hours=?,due=?,target=?,port=?
                              WHERE id=? AND ct=?""",
                           (name, cmd, hours, due, target, port, int(form["id"]), ct))
        elif action == "run":
            db.execute("""INSERT INTO runs(service,command,status,target,port)
                          SELECT id,command,'Wartet',target,port FROM services WHERE id=? AND target!=''""",
                       (int(form["id"]),))
        else:
            raise ValueError
        if not db.execute("SELECT changes()").fetchone()[0]:
            raise ValueError
        db.commit()
        wake.set()
    except Exception:
        db.rollback()
        raise


def claim(db):
    with db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""INSERT OR IGNORE INTO runs(service,command,status,target,port)
                      SELECT id,command,'Wartet',target,port FROM services WHERE due<=unixepoch()""")
        job = db.execute("""SELECT r.id,r.command,r.target,r.port,s.ct,s.id AS sid
                            FROM runs r JOIN services s ON s.id=r.service
                            WHERE status='Wartet' ORDER BY r.id LIMIT 1""").fetchone()
        if job:
            db.execute("UPDATE runs SET started=unixepoch(),status='Läuft' WHERE id=?",
                       (job["id"],))
            db.execute("""UPDATE services SET due=unixepoch()+hours*3600
                          WHERE id=? AND due<=unixepoch()""", (job["sid"],))
        return job


def execute(db, job, timeout=3600):
    rid = job["id"]
    code = None
    status = "Fehler"
    note = ""
    try:
        with subprocess.Popen(ssh_args(job), stdin=subprocess.DEVNULL,
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              start_new_session=True) as proc:
            try:
                output, _ = proc.communicate(timeout=timeout)
            except subprocess.TimeoutExpired as exc:
                os.killpg(proc.pid, signal.SIGKILL)
                output = exc.output or b""
                status = "Zeitlimit"
                note = "\nSSH stopped. Check for running processes in the container."
            else:
                code = proc.returncode
                if code == 0:
                    status = "Erfolgreich"
        log = output.decode(errors="replace") + note
    except Exception as exc:
        log = str(exc)
    db.execute("""UPDATE runs SET finished=unixepoch(),status=?,code=?,output=?
                  WHERE id=?""", (status, code, log, rid))


def worker():
    db = connect()
    lock = (BASE.parent / "update.lock").open() if (BASE.parent / "update.lock").exists() else None
    while True:
        try:
            wake.clear()
            if lock:
                fcntl.flock(lock, fcntl.LOCK_SH)
            job = claim(db)
            if job:
                execute(db, job)
                continue
        except Exception:
            traceback.print_exc()
        finally:
            if lock:
                fcntl.flock(lock, fcntl.LOCK_UN)
        wake.wait(15)


def stamp(value):
    return datetime.fromtimestamp(value).strftime("%Y-%m-%d · %H:%M:%S") if value else "–"


def form_start(action, sid=""):
    return f"""<form method="post" action="/">
    <input type=hidden name=token value="{TOKEN}">
    <input type=hidden name=action value="{action}">
    <input type=hidden name=id value="{sid}">"""


DOCKER_COMMAND = "sudo -n /usr/local/sbin/pve-center-docker"
DOCKER_SETUP = r"""sh <<'SETUP'
set -eu
[ "$(id -u)" = 0 ] || exit 1
cd /
id updates >/dev/null
docker compose version
if ! command -v visudo >/dev/null; then
    apt-get update
    apt-get install -y sudo
fi
umask 077
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cat > "$tmp/helper" <<'SCRIPT'
#!/bin/bash
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin HOME=/root
unset DOCKER_HOST DOCKER_CONTEXT COMPOSE_FILE COMPOSE_PROJECT_NAME COMPOSE_REMOVE_ORPHANS
config=/etc/pve-center-compose.list
[[ -r $config ]] || { echo "Missing project list: $config" >&2; exit 1; }
count=0
while IFS= read -r -u 3 line || [[ -n $line ]]; do
    [[ -n $line && $line != '#'* ]] || continue
    options=()
    if [[ $line == 'remove-orphans '* ]]; then
        options=(--remove-orphans)
        line=${line#remove-orphans }
    fi
    [[ $line == /* ]] || { echo "Expected an absolute directory: $line" >&2; exit 1; }
    cd -- "$line"
    [[ -f compose.yaml || -f compose.yml || -f docker-compose.yml || -f docker-compose.yaml ]] ||
        { echo "No Compose file in $line" >&2; exit 1; }
    echo "Project: $line"
    configured=$(docker compose config --services)
    running=$(docker compose ps --status running --services)
    services=()
    while IFS= read -r service; do
        if [[ -n $service ]] && grep -Fxq -- "$service" <<< "$running"; then
            services+=("$service")
        fi
    done <<< "$configured"
    if (( ! ${#services[@]} )); then
        echo "No running services. Skipping."
        continue
    fi
    # Include earlier stopped replicas, but exclude one-off compose run jobs.
    ids=$(docker compose ps -a -q "${services[@]}")
    [[ -n $ids ]] || exit 1
    mapfile -t containers <<< "$ids"
    format='{{.Id}} {{.Image}} {{index .Config.Labels "com.docker.compose.service"}} {{index .Config.Labels "com.docker.compose.container-number"}} {{index .Config.Labels "com.docker.compose.oneoff"}} {{.State.Status}}'
    before=$(docker inspect --type container --format "$format" "${containers[@]}")
    docker compose pull "${services[@]}"
    docker compose up -d --wait --wait-timeout 180 --no-deps --no-build "${options[@]}" "${services[@]}"
    ids=$(docker compose ps -q --status running "${services[@]}")
    [[ -n $ids ]] || exit 1
    mapfile -t containers <<< "$ids"
    after=$(docker inspect --type container --format "$format" "${containers[@]}")
    images=()
    while read -r id image service replica oneoff state; do
        [[ ${oneoff,,} == false && $replica =~ ^[0-9]+$ ]] || continue
        if [[ $state == running ]]; then
            images+=("$image")
        fi
        if [[ $state == exited || $state == running ]]; then
            while read -r current new_image name number job status; do
                if [[ $status == running && ${job,,} == false && $service == "$name" &&
                      $replica == "$number" && $id != "$current" && $image != "$new_image" ]]; then
                    # Compose may already have removed it. Never force a restarted container.
                    if [[ $(docker container inspect --format '{{.State.Status}}' "$id" 2>/dev/null) == exited ]]; then
                        docker container rm "$id" || echo "Container retained: $id" >&2
                    fi
                    images+=("$image")
                    break
                fi
            done <<< "$after"
        fi
    done <<< "$before"
    dangling=$(docker image ls --quiet --no-trunc --filter dangling=true)
    while IFS= read -r image; do
        if [[ $image == sha256:* ]] && grep -Fxq -- "$image" <<< "$dangling"; then
            users=$(docker ps -aq --filter "ancestor=$image")
            if [[ -z $users ]]; then
                docker image rm --no-prune "$image" || echo "Image retained: $image" >&2
            fi
        fi
    done < <(printf '%s\n' "${images[@]}" | sort -u)
    ((count+=1))
done 3< "$config" < /dev/null
(( count > 0 )) || { echo "No running Compose projects found." >&2; exit 1; }
SCRIPT
echo 'updates ALL=(root) NOPASSWD: /usr/local/sbin/pve-center-docker ""' > "$tmp/rule"
visudo -cf "$tmp/rule"
install -D -o root -g root -m 0755 "$tmp/helper" /usr/local/sbin/pve-center-docker
install -o root -g root -m 0440 "$tmp/rule" /etc/sudoers.d/pve-center-docker
touch /etc/pve-center-compose.list
chown root:root /etc/pve-center-compose.list
chmod 600 /etc/pve-center-compose.list
visudo -c
runuser -u updates -- sudo -n -l /usr/local/sbin/pve-center-docker
SETUP"""

PRESETS = {
    "docker": ("Docker Compose", DOCKER_COMMAND),
    "combined": ("APT + Docker Compose", "sudo -n /usr/local/sbin/pve-center-upgrade && " + DOCKER_COMMAND),
    "apt": ("APT", "sudo -n /usr/local/sbin/pve-center-upgrade"),
    "community": ("Community Scripts + APT (if available)", "update"),
}

EDITOR_JS = """const method = document.querySelector('#update-method');
const custom = document.querySelector('#custom-command');
function showMethod() {
  for (const panel of document.querySelectorAll('[data-method]')) {
    panel.hidden = panel.dataset.method !== method.value;
  }
  custom.disabled = method.value !== 'custom';
  custom.required = !custom.disabled;
}
method.addEventListener('change', showMethod);
window.addEventListener('pageshow', showMethod);
showMethod();"""
EDITOR_HASH = base64.b64encode(hashlib.sha256(EDITOR_JS.encode()).digest()).decode()


def command_editor(command):
    selected = next((key for key, (_, value) in PRESETS.items() if command == value), "custom")
    labels = {key: label for key, (label, _) in PRESETS.items()}
    labels["custom"] = "Custom command"
    options = "".join(f'<option value="{key}"{" selected" if key == selected else ""}>{label}</option>'
                      for key, label in labels.items())
    panels = "".join(f"""<div data-method="{key}"><pre>{escape(value)}</pre>
        <a href="/guide#{key}" target="_blank" rel="noopener">Set up {label} ↗</a></div>"""
                     for key, (label, value) in PRESETS.items())
    draft = command if selected == "custom" else ""
    return f"""<div class="method"><label>Update method
    <select name="method" id="update-method">{options}</select></label>
    {panels}
    <div data-method="custom"><label>Container command
    <textarea id="custom-command" name="command" maxlength="4096" rows="4"
    placeholder="id &amp;&amp; hostname">{escape(draft)}</textarea></label>
    <p>The exact command <code>update</code> upgrades target packages with APT when available, then runs Community Scripts.</p></div>
    </div><script>{EDITOR_JS}</script>"""


def editor(s=None):
    data = s or dict(id="", name="", ct="", target="", port=22, command="", hours=0)
    help_link = '<p><a href="/guide" target="_blank" rel="noopener">Open the LXC setup guide in a new tab ↗</a></p>'
    return help_link + form_start("edit" if s else "add", data["id"]) + f"""
    <label>Service name<input name=name required maxlength=80 value="{escape(data['name'])}"></label>
    <label>Container ID<input name=ct type=number min=100 max=999999999 required
    value="{data['ct']}" {'readonly' if s else ''}></label>
    <label>SSH destination (user@address)<input name=target required
    placeholder="updates@192.168.1.101" value="{escape(data['target'])}"></label>
    <label>SSH port<input type=number name=port min=1 max=65535 required value="{data['port']}"></label>
    {command_editor(data["command"])}
    <label>Interval in hours · 0 for manual runs
    <input name=hours type=number min=0 max=8760 required value="{data['hours']}"></label>
    <p>The first automatic run starts one interval after saving.</p>
    <button>Save</button></form>"""


# Keep persisted states compatible with previous releases.
def status_label(value):
    return {"Erfolgreich": "Successful", "Abgebrochen": "Interrupted",
            "Wartet": "Queued", "Läuft": "Running", "Fehler": "Failed",
            "Zeitlimit": "Timed out"}.get(value, "Never run")


def dashboard(db):
    rows = db.execute("""SELECT s.*,r.status,r.started,
        (SELECT max(finished) FROM runs WHERE service=s.id AND status='Erfolgreich') AS success
        FROM services s LEFT JOIN runs r ON r.id=(
        SELECT max(id) FROM runs WHERE service=s.id)
        ORDER BY s.name COLLATE NOCASE""").fetchall()
    html = f"""<header><h1>Services <small>{len(rows)}</small></h1>
    <a class=primary href="/new">+ Add service</a></header>"""
    if not rows:
        return html + "<article>No services yet. <a href='/guide'>Connect your first LXC →</a></article>"
    for s in rows:
        sid = s["id"]
        status = s["status"] or "Never run"
        busy = status in ("Wartet", "Läuft")
        schedule = f"Every {s['hours']} h" if s["hours"] else "Manual"
        html += f"""<article><header><h2>{escape(s['name'])} <small>LXC {s['ct']}</small> <small>{escape(s['target']) or 'Missing SSH destination'} · Port {s['port']}</small></h2>
        <b class="{status_label(status).replace(' ', '-')}">{status_label(status)}</b></header>
        <section><div>Last success<strong>{stamp(s['success'])}</strong></div>
        <div>Last started<strong>{stamp(s['started'])}</strong></div>
        <div>Next run · {schedule}<strong>{stamp(s['due'])}</strong></div></section>
        <footer><a href="/logs/{sid}">Logs</a><a href="/edit/{sid}">Edit</a>
        {form_start('run',sid)}<button {'disabled' if busy or not s["target"] else ''}>Run now</button></form>
        </footer></article>"""
    return html


BASE = Path(__file__).resolve().parent
UPDATE_STATUS = Path("/run/pve-center-status.json")


def system_status():
    try:
        data = json.loads(UPDATE_STATUS.read_text())
        if data["busy"] and time.time() - data["at"] > 245:
            return {"message": "Request timed out. Check again."}
        return data
    except FileNotFoundError:
        return {"message": "No checks since startup."}


# Existing installations can still have the original systemd updater.
def update_message(message):
    translations = {
        'Bitte später erneut versuchen.': 'Try again later.',
        'Unerwartete Dateigröße.': 'Unexpected file size.',
        'HTTPS-Startprüfung fehlgeschlagen.': 'HTTPS startup check failed.',
        'Ein Dienst wird aktualisiert. Später erneut versuchen.': 'A service update is running. Try again later.',
        'Start fehlgeschlagen. Vorherige Programmversion wiederhergestellt.': 'Startup failed. Previous version restored.',
        'Ungültige GitHub-Version.': 'Invalid GitHub revision.',
        'Das Update-Center ist aktuell.': 'The dashboard is up to date.',
        'Eine neue Version ist verfügbar.': 'A new version is available.',
        'main hat sich geändert. Bitte erneut prüfen.': 'The main branch has changed. Check again.',
        'Update erfolgreich installiert.': 'Update installed successfully.',
        'Prüfe GitHub …': 'Checking GitHub …',
        'Installation läuft …': 'Installing update …',
        'Aktualisierung fehlgeschlagen. Siehe journalctl -u pve-center-updater.': 'Update failed. See journalctl -u pve-center-updater.',
    }
    if message.startswith("GitHub HTTP "):
        return message.replace("Bitte später erneut versuchen.", "Try again later.").replace("Token und Leserechte prüfen.", "Check token permissions.")
    return translations.get(message, message)


def system_page():
    info = system_status()
    current = (BASE / "REVISION").read_text().strip() if (BASE / "REVISION").exists() else "local"
    latest = info.get("latest")
    body = f"""<h1>System</h1><article><h2>Update-Center</h2>
    <p>Installed · <code>{escape(current[:12])}</code></p>
    <p>{escape(update_message(info['message']))}</p>"""
    if info.get("busy"):
        return body + '<p>Sign in again after the restart.</p></article>'
    if latest and latest != current:
        body += f"""<p><a href="https://github.com/Buggenbrood/pve-update-center/commit/{latest}">
        main · {latest[:12]}</a></p>
        <p>Installing the update restarts the dashboard and signs you out.</p>"""
    body += '<footer>'
    for action, label in [("check", "Check for updates"), (latest, "Install update")]:
        if action and action != current:
            body += f"""<form method="post" action="/system">
            <input type=hidden name=token value="{TOKEN}">
            <button name=action value="{action}">{label}</button></form>"""
    return body + "</footer></article>"


def request_update(action):
    info = system_status()
    if info.get("busy") or not action or action not in ("check", info.get("latest")):
        raise ValueError
    with socket.socket(socket.AF_UNIX) as client:
        client.settimeout(5)
        client.connect("/run/pve-center-updater.sock")
        client.sendall(action.encode() + b"\n")
        if client.recv(2) != b"OK":
            raise OSError


PUBLIC_KEY = Path("/etc/pve-update-center/id_ed25519.pub")


APT_SETUP = r'''sh <<'SETUP'
#!/bin/sh
set -eu
[ "$(id -u)" = 0 ] || { echo "Run as root on the target LXC."; exit 1; }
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
''' + APT_RUN + '''
SCRIPT
echo 'updates ALL=(root) NOPASSWD: /usr/local/sbin/pve-center-upgrade ""' > "$tmp/rule"
visudo -cf "$tmp/rule"
install -D -o root -g root -m 0755 "$tmp/upgrade" /usr/local/sbin/pve-center-upgrade
install -o root -g root -m 0440 "$tmp/rule" /etc/sudoers.d/pve-center-upgrade
visudo -c
runuser -u updates -- sudo -n -l /usr/local/sbin/pve-center-upgrade
SETUP'''


GUIDE_JS = r'''const ip = document.querySelector('#target-ip');
const port = document.querySelector('#target-port');
const command = document.querySelector('#host-command');
const template = command.textContent;
const error = document.querySelector('#target-error');
const pending = new WeakMap();

for (const block of document.querySelectorAll('.guide pre')) {
  const box = document.createElement('div');
  box.className = 'snippet';
  block.before(box);
  const button = document.createElement('button');
  button.type = 'button';
  button.textContent = 'Copy';
  button.setAttribute('aria-live', 'polite');
  box.append(button, block);
  box.addEventListener('click', async event => {
    if (button.disabled || (event.target !== button && !getSelection().isCollapsed)) return;
    const value = block.textContent;
    clearTimeout(pending.get(button));
    try {
      await navigator.clipboard.writeText(value);
      if (value !== block.textContent) return;
      button.textContent = '✓ Copied';
    } catch {
      const selection = getSelection();
      selection.selectAllChildren(block);
      let copied = false;
      try { copied = document.execCommand('copy'); } catch {}
      if (copied) selection.removeAllRanges();
      button.textContent = copied ? '✓ Copied' : 'Selected · Ctrl/Cmd + C';
    }
    pending.set(button, setTimeout(() => button.textContent = 'Copy', 2200));
  });
}

function updateTarget() {
  const address = ip.value.trim();
  const parts = address.split('.');
  const validIP = parts.length === 4 &&
    parts.every(p => /^(0|[1-9][0-9]{0,2})$/.test(p) && Number(p) <= 255);
  const validPort = /^[1-9][0-9]{0,4}$/.test(port.value) && Number(port.value) <= 65535;
  const valid = validIP && validPort;
  const host = port.value === '22' ? address : '[' + address + ']:' + port.value;
  error.textContent = !validIP ? 'Enter the IPv4 address of the target LXC.' :
    !validPort ? 'Enter a port between 1 and 65535.' : '';
  ip.setAttribute('aria-invalid', String(!validIP && !!address));
  port.setAttribute('aria-invalid', String(!validPort));
  command.textContent = valid ? template.replace('TARGET_ADDRESS', host) : 'Check the destination first.';
  document.querySelector('#ssh-target').textContent = valid ? 'updates@' + address : '–';
  document.querySelector('#ssh-port').textContent = validPort ? port.value : '–';
  for (const block of [command, document.querySelector('#ssh-target')]) {
    const button = block.previousElementSibling;
    button.disabled = !valid;
    button.textContent = 'Copy';
  }
}
ip.addEventListener('input', updateTarget);
port.addEventListener('input', updateTarget);
updateTarget();
'''
GUIDE_HASH = base64.b64encode(hashlib.sha256(GUIDE_JS.encode()).digest()).decode()


def setup_command(script):
    # Quote each line separately so Bash can rebuild nested here-documents.
    return shlex.join(["printf", r"%s\n", *script.splitlines()]) + " | sh"


def guide():
    try:
        parts = PUBLIC_KEY.read_text().split()
    except (OSError, UnicodeError):
        parts = []
    key = "cat /etc/pve-update-center/id_ed25519.pub"
    hint = "Run this command as root on the management LXC and copy the output."
    if len(parts) >= 2 and parts[0] == "ssh-ed25519" and re.fullmatch(r"[A-Za-z0-9+/]+=*", parts[1]):
        key = " ".join(parts[:2])
        hint = "Copy the public key of your update center."
    return f"""<main class="guide">
    <h1>Connect an LXC container</h1>
    <p>Open both Proxmox consoles as root. The colors show where to run each step. Click a code block to copy one line into Bash. Long commands may wrap on screen.</p>
    <div class="legend"><span class="target">Target LXC · Service</span>
    <span class="management">Management LXC · Update-Center</span></div>

    <article class="target"><small>1 · Target LXC</small><h2>Set up SSH and the user account</h2>
    <p>Check the hostname and note the IPv4 address for step 5.</p>
    <pre>hostname &amp;&amp; ip -4 -brief address</pre>
    <p>Install the SSH server if needed. Allow SSH connections from your management network.</p>
    <pre>apt-get update &amp;&amp; apt-get install -y openssh-server &amp;&amp; systemctl enable --now ssh</pre>
    <p>This Debian example uses the <code>updates</code> account. Create it if it does not exist.</p>
    <pre>adduser --disabled-password --gecos "" updates</pre></article>

    <article class="management"><small>2 · Management LXC</small><h2>Get the public key</h2>
    <p>{hint} Keep the line starting with <code>ssh-ed25519</code> for step 3. Leave the private key on the management LXC.</p>
    <pre>{escape(key)}</pre></article>

    <article class="target"><small>3 · Target LXC</small><h2>Authorize the public key</h2>
    <p>Run the block below. At the prompt, paste the public key from step 2 and press Enter. Existing keys are preserved.</p>
    <pre>install -d -m 700 -o updates -g updates /home/updates/.ssh &amp;&amp; runuser -u updates -- bash -c 'read -rp "Public key: " key &amp;&amp; umask 077 &amp;&amp; printf "\\nrestrict %s\\n" "$key" &gt;&gt; /home/updates/.ssh/authorized_keys &amp;&amp; chmod 600 /home/updates/.ssh/authorized_keys'</pre></article>

    <article class="target"><small>4 · Target LXC</small><h2>Display the host key</h2>
    <p>Keep this output visible in the Proxmox console for step 5. The host key identifies the target container.</p>
    <pre>cat /etc/ssh/ssh_host_ed25519_key.pub</pre></article>

    <article class="management"><small>5 · Management LXC</small><h2>Register the host key</h2>
    <p>Enter the IPv4 address from step 1. The command below and the SSH destination in step 6 will update automatically.</p>
    <div class="address"><label>Target IP<input id="target-ip" placeholder="192.168.1.101"
    autocomplete="off" inputmode="decimal" aria-describedby="target-error"></label>
    <label>SSH port<input id="target-port" value="22" inputmode="numeric" aria-describedby="target-error"></label></div>
    <div id="target-error" role="status"></div>
    <p>Paste the entire block into Bash. At the <strong>Host key</strong> prompt, paste the full output from step 4 and press Enter.</p>
    <pre id="host-command">read -rp "Host key: " hostkey &amp;&amp; printf '\\n%s %s\\n' 'TARGET_ADDRESS' "$hostkey" &gt;&gt; /etc/pve-update-center/known_hosts</pre>
    <noscript>Enable JavaScript to generate and copy the command for your address.</noscript></article>

    <article class="management"><small>6 · Management LXC · Dashboard</small><h2>Add and test the service</h2>
    <p>Open the form and enter your service name and CT ID. <strong>The SSH destination determines where commands run.</strong> The CT ID is a label only.</p>
    <dl><dt>Service name</dt><dd>Web server</dd><dt>Container ID</dt><dd>101</dd>
    <dt>SSH destination</dt><dd><pre id="ssh-target">–</pre></dd><dt>SSH port</dt><dd id="ssh-port">22</dd>
    <dt>Update method</dt><dd>Custom command</dd>
    <dt>Container command</dt><dd><pre>id &amp;&amp; hostname</pre></dd>
    <dt>Interval in hours</dt><dd>0 · manual</dd></dl>
    <a class="primary" href="/new" target="_blank" rel="noopener">+ Add service ↗</a>
    <p>Select <strong>Save</strong>, then <strong>Run now</strong>. Open the latest run under <strong>Logs</strong>. Check for exit code 0, the <code>updates</code> user and the expected hostname.</p></article>

    <article class="target" id="apt"><small>7 · Target LXC · Optional</small><h2>Authorize update commands</h2>
    <p>Set up the permissions for the methods you plan to use.</p>
    <h3 id="community">Community Scripts · OS and application updates</h3>
    <p>Reinstall this helper on existing targets to enable OS updates. For containers with an executable <code>/usr/bin/update</code>, run this block once as root on the target. It creates the <code>pve-center-community</code> helper and a matching sudo rule for <code>updates</code>. Setup does not start an update.</p><p>The updater can download and run additional code as root. Only enable it for trusted installations. Skip this step if you already connect as root.</p>
    <pre>{escape(setup_command(COMMUNITY_SETUP))}</pre>
    <h3 id="debian">Debian · System package updates</h3>
    <p>Run this block once as root on the target. It installs sudo if needed and lets <code>updates</code> run the specified helper as root without arguments. It replaces the <code>pve-center-upgrade</code> files in /usr/local/sbin and /etc/sudoers.d. Setup does not upgrade packages.</p>
    <pre>{escape(setup_command(APT_SETUP))}</pre>
    <h3 id="docker">Docker Compose</h3>
    <p>For running projects with registry images and a recent Docker Compose v2 plugin, run this block as root on the target. It installs the helper for <code>updates</code> without starting an update.</p>
    <pre>{escape(setup_command(DOCKER_SETUP))}</pre>
    <p>As root, enter one absolute project directory per line. Each must contain its own Compose file. Only use trusted projects whose configuration, .env files and directories cannot be modified by the SSH account.</p>
    <pre>editor /etc/pve-center-compose.list</pre>
    <p>Example project entry</p><pre>/opt/stacks/cloud</pre>
    <p>Compose replaces changed containers. After startup succeeds, the helper removes unused, untagged predecessor images. Only for a complete project definition, you can prefix the path with <code>remove-orphans </code> to also delete containers for removed services in that project. This discards their writable layers. Back up persistent data before the first run.</p>
    <h3 id="combined">APT + Docker Compose</h3>
    <p>Set up both helpers and check for errors. Compose runs only after APT succeeds.</p></article>
    <article class="management"><small>8 · Management LXC · Dashboard</small>
    <h2>Enable updates</h2><p>Choose an option under <strong>Edit → Update method</strong>. The dashboard fills in the command automatically.</p>
    <h3>Community Scripts</h3>
    <pre>update</pre>
    <p>On targets with APT, package upgrades run first. If APT fails, the application update is skipped. The dashboard sets <code>PHS_SILENT=1</code>. Some applications still require input. Check the first run and installed version before scheduling updates.</p>
    <h3>Docker Compose or APT + Docker Compose</h3>
    <p>Choose the combined method to update packages and applications together. For independent schedules, create two services with the same CT ID.</p>
    <h3>APT · Debian package updates</h3>
    <pre>sudo -n /usr/local/sbin/pve-center-upgrade</pre>
    <p>Check your backup. Save with interval 0 and select <strong>Run now</strong>. Services may restart. Review the log before scheduling updates. An interval of 24 schedules the first run 24 hours after saving.</p></article>
    <article><h2>Troubleshooting</h2>
    <details><summary>APT · Could not open lock file (13: Permission denied)</summary>
    <p>The SSH user lacks write access. Set up <a href="#apt">APT permissions in step 7</a> and select APT. Do not delete lock files.</p></details>
    <details><summary>Permission denied (publickey)</summary><p>Check the username, file permissions and public key in authorized_keys from step 3.</p></details>
    <details><summary>Host key verification failed</summary><p>Check the address, port and host key from steps 4 and 5. Verify any changed key in the target's Proxmox console first.</p></details>
    <details><summary>Connection refused or timed out</summary><p>Check that the target is running, its address is correct and the SSH port is reachable. Run <code>systemctl status ssh</code> on the target to check the server.</p></details>
    </article></main><script type="text/javascript">{GUIDE_JS}</script>"""


def page(db, path):
    if path == "/":
        body = dashboard(db)
    elif path in ("/guide", "/anleitung"):
        body = guide()
    elif path == "/system":
        body = system_page()
    elif path == "/new":
        body = "<h1>Add service</h1><article>" + editor() + "</article>"
    else:
        match = re.fullmatch(r"/(logs|edit|run)/([0-9]{1,18})", path)
        if not match:
            return None
        mode, sid = match.groups()
        if mode == "run":
            r = db.execute("SELECT * FROM runs WHERE id=?", (sid,)).fetchone()
            if not r:
                return None
            body = f"""<a href="/logs/{r['service']}">← All runs</a>
            <h1>Run #{sid} · {status_label(r['status'])}</h1>
            {stamp(r['started'])} to {stamp(r['finished'])} · Exit code {r['code'] if r['code'] is not None else '–'}
            <p>{escape(r['target'])} · Port {r['port']}</p><pre>$ {escape(r['command'])}\n\n{escape(r['output'])}</pre>"""
        else:
            s = db.execute("SELECT * FROM services WHERE id=?", (sid,)).fetchone()
            if not s:
                return None
            body = f"<h1>{escape(s['name'])} · LXC {s['ct']}</h1><article>"
            if mode == "edit":
                body += editor(s)
            else:
                runs = db.execute("SELECT id,status,started FROM runs WHERE service=? ORDER BY id DESC", (sid,))
                body += "".join(f"""<p><a href="/run/{r['id']}">#{r['id']} · {stamp(r['started'])} · {status_label(r['status'])} →</a></p>""" for r in runs) or "No runs yet."
            body += "</article>"
    refresh = '<meta http-equiv="refresh" content="15">' if path == "/" else ""
    if path == "/system" and system_status().get("busy"):
        refresh = '<meta http-equiv="refresh" content="4">'
    return f"""<!doctype html><html lang=en><meta charset=utf-8>
    <meta name=viewport content="width=device-width, initial-scale=1">{refresh}
    <title>PVE Update-Center</title><style>{STYLE}</style>
    <nav><a href="/">▦ &nbsp; PVE Update-Center</a> <a href="/guide">Guide</a> <a href="/system">System</a> <form method="post" action="/logout"><input type="hidden" name="token" value="{TOKEN}"><button>Sign out</button></form></nav>{body}</html>"""


STYLE = Path(__file__).with_name("style.css").read_text()


class Server(ThreadingHTTPServer):
    tls = None

    def get_request(self):
        sock, addr = super().get_request()
        sock.settimeout(20)
        if self.tls:
            # Handshake on first read in the request thread.
            sock = self.tls.wrap_socket(sock, server_side=True, do_handshake_on_connect=False)
        return sock, addr


SESSION_SECONDS = 8 * 3600
sessions = {}
session_lock = threading.Lock()
cookie_name = "pve_session" if HOST == "127.0.0.1" else "__Host-pve_session"


def login_page(error=False):
    message = '<p role="alert">Incorrect username or password.</p>' if error else ""
    return f"""<!doctype html><html lang="en"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Sign in · PVE Update-Center</title><style>{STYLE}</style>
    <main class="login"><article><div class="brand">▦ &nbsp; PVE Update-Center</div>
    <h1>Sign in</h1>{message}
    <form method="post" action="/login">
    <label>Username<input name="username" autocomplete="username" required autofocus></label>
    <label>Password<input type="password" name="password" autocomplete="current-password" required></label>
    <button>Sign in</button></form></article></main></html>"""


class Handler(BaseHTTPRequestHandler):
    def html(self, content, status=200):
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Security-Policy",
                         f"default-src 'none'; script-src 'sha256-{GUIDE_HASH}' 'sha256-{EDITOR_HASH}'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'")
        self.end_headers()
        self.wfile.write(content.encode())

    def redirect(self, sid=None, location="/"):
        self.send_response(303)
        self.send_header("Location", location)
        self.send_header("Cache-Control", "no-store")
        if sid is not None:
            secure = "; Secure" if HOST != "127.0.0.1" else ""
            self.send_header("Set-Cookie", f"{cookie_name}={sid}; Path=/; HttpOnly; SameSite=Strict"
                             f"; Max-Age={SESSION_SECONDS if sid else 0}{secure}")
        self.end_headers()

    def handle_request(self, post=False):
        if self.headers.get("Host") not in (f"{HOST}:{PORT}", f"localhost:{PORT}"):
            return self.send_error(403)
        if post and self.headers.get("Sec-Fetch-Site") not in (None, "same-origin", "none"):
            return self.send_error(403)
        cookies = SimpleCookie()
        try:
            cookies.load(self.headers.get("Cookie", ""))
        except CookieError:
            return self.send_error(400)
        sid = cookies[cookie_name].value if cookie_name in cookies else ""
        with session_lock:
            now = time.monotonic()
            for key, expiry in list(sessions.items()):
                if expiry <= now:
                    del sessions[key]
            authenticated = sid in sessions

        if post:
            try:
                size = int(self.headers.get("Content-Length", "0"))
                if not 0 < size <= 65536:
                    return self.send_error(400)
                fields = parse_qs(self.rfile.read(size).decode(), max_num_fields=12)
                form = {k: v[0] for k, v in fields.items()}
            except ValueError:
                return self.send_error(400)
            if self.path == "/login":
                if form.get("username") != "admin" or not secrets.compare_digest(
                        form.get("password", "").encode(), PASSWORD):
                    time.sleep(0.5)
                    return self.html(login_page(True), 403)
                new_sid = secrets.token_urlsafe(32)
                with session_lock:
                    sessions.pop(sid, None)
                    if len(sessions) >= 128:
                        del sessions[next(iter(sessions))]
                    sessions[new_sid] = time.monotonic() + SESSION_SECONDS
                return self.redirect(new_sid)
            if not authenticated or form.get("token") != TOKEN:
                return self.send_error(403)
            if self.path == "/logout":
                with session_lock:
                    sessions.pop(sid, None)
                return self.redirect("")
            if self.path == "/system":
                try:
                    request_update(form.get("action"))
                except ValueError:
                    return self.send_error(409)
                except OSError:
                    return self.send_error(503, "Update service unavailable")
                return self.redirect(location="/system")
            if self.path != "/":
                return self.send_error(404)
        elif not authenticated:
            return self.html(login_page()) if self.path == "/" else self.redirect()

        db = connect()
        try:
            if post:
                change(db, form)
                return self.redirect()
            content = page(db, self.path)
            if content is None:
                return self.send_error(404)
            return self.html(content)
        except sqlite3.IntegrityError:
            self.send_error(409, "Name already taken or run already queued")
        except (ValueError, KeyError, OverflowError):
            self.send_error(400, "Check your entries")
        finally:
            db.close()

    def do_GET(self):
        self.handle_request()

    def do_POST(self):
        self.handle_request(True)


if __name__ == "__main__":
    os.umask(0o077)
    password = os.environ.pop("CENTER_PASSWORD")
    if len(password) < 16:
        raise SystemExit("At least 16 characters required")
    PASSWORD = password.encode()
    server = Server((HOST, PORT), Handler)
    if HOST != "127.0.0.1":
        server.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        server.tls.minimum_version = ssl.TLSVersion.TLSv1_2
        server.tls.load_cert_chain("/etc/pve-update-center/https.crt",
                                   "/etc/pve-update-center/https.key")
    initial = connect()
    initialize(initial)
    initial.close()
    threading.Thread(target=worker, daemon=True).start()
    server.serve_forever()
