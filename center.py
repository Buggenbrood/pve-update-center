import base64
import hashlib
import fcntl
import json
import socket
from http.cookies import CookieError, SimpleCookie
import os
import re
import secrets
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


COMMUNITY_RUN = """set -eu
cd /root
export HOME=/root PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export PHS_SILENT=1 DEBIAN_FRONTEND=noninteractive TERM=dumb
if [ ! -x /usr/bin/update ]; then
    echo "Community Scripts fehlt: /usr/bin/update ist nicht ausführbar." >&2
    exit 127
fi
exec /usr/bin/update"""

COMMUNITY_HELPER = "/usr/local/sbin/pve-center-community"
COMMUNITY_SETUP = """sh <<'SETUP'
set -eu
[ "$(id -u)" = 0 ] || { echo "Als root im Ziel-LXC ausführen."; exit 1; }
id updates >/dev/null
[ -x /usr/bin/update ] || { echo "Community Scripts fehlt: /usr/bin/update"; exit 1; }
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
            'echo "Community Scripts: Freigabe fehlt. Siehe Anleitung, Schritt 7." >&2; '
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
                note = "\nSSH beendet. Prozess im Container prüfen."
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
    return datetime.fromtimestamp(value).strftime("%d.%m.%Y · %H:%M:%S") if value else "–"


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
[[ -r $config ]] || { echo "Projektliste fehlt: $config" >&2; exit 1; }
count=0
while IFS= read -r -u 3 line || [[ -n $line ]]; do
    [[ -n $line && $line != '#'* ]] || continue
    options=()
    if [[ $line == 'remove-orphans '* ]]; then
        options=(--remove-orphans)
        line=${line#remove-orphans }
    fi
    [[ $line == /* ]] || { echo "Absolutes Verzeichnis erwartet: $line" >&2; exit 1; }
    cd -- "$line"
    [[ -f compose.yaml || -f compose.yml || -f docker-compose.yml || -f docker-compose.yaml ]] ||
        { echo "Keine Compose-Datei in $line" >&2; exit 1; }
    echo "Projekt: $line"
    configured=$(docker compose config --services)
    running=$(docker compose ps --status running --services)
    services=()
    while IFS= read -r service; do
        if [[ -n $service ]] && grep -Fxq -- "$service" <<< "$running"; then
            services+=("$service")
        fi
    done <<< "$configured"
    if (( ! ${#services[@]} )); then
        echo "Keine aktiven Dienste, übersprungen."
        continue
    fi
    ids=$(docker compose ps -q --status running)
    [[ -n $ids ]] || exit 1
    mapfile -t containers <<< "$ids"
    before=$(docker inspect --type container --format '{{.Image}}' "${containers[@]}" | sort -u)
    docker compose pull "${services[@]}"
    docker compose up -d --wait --wait-timeout 180 --no-deps --no-build "${options[@]}" "${services[@]}"
    dangling=$(docker image ls --quiet --no-trunc --filter dangling=true)
    while IFS= read -r image; do
        if [[ $image == sha256:* ]] && grep -Fxq -- "$image" <<< "$dangling"; then
            users=$(docker ps -aq --filter "ancestor=$image")
            if [[ -z $users ]]; then
                docker image rm --no-prune "$image" || echo "Image beibehalten: $image" >&2
            fi
        fi
    done <<< "$before"
    ((count+=1))
done 3< "$config" < /dev/null
(( count > 0 )) || { echo "Keine aktiven Compose-Projekte gefunden." >&2; exit 1; }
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
    "community": ("Community Scripts", "update"),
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
    labels["custom"] = "Eigener Update-Befehl"
    options = "".join(f'<option value="{key}"{" selected" if key == selected else ""}>{label}</option>'
                      for key, label in labels.items())
    panels = "".join(f"""<div data-method="{key}"><pre>{escape(value)}</pre>
        <a href="/anleitung#{key}" target="_blank" rel="noopener">{label} einrichten ↗</a></div>"""
                     for key, (label, value) in PRESETS.items())
    draft = command if selected == "custom" else ""
    return f"""<div class="method"><label>Update-Methode
    <select name="method" id="update-method">{options}</select></label>
    {panels}
    <div data-method="custom"><label>Befehl im Container
    <textarea id="custom-command" name="command" maxlength="4096" rows="4"
    placeholder="id &amp;&amp; hostname">{escape(draft)}</textarea></label>
    <p>Der einzelne Befehl <code>update</code> verwendet Community Scripts.</p></div>
    </div><script>{EDITOR_JS}</script>"""


def editor(s=None):
    data = s or dict(id="", name="", ct="", target="", port=22, command="", hours=0)
    help_link = '<p><a href="/anleitung" target="_blank" rel="noopener">LXC verbinden – Anleitung in neuem Tab öffnen ↗</a></p>'
    return help_link + form_start("edit" if s else "add", data["id"]) + f"""
    <label>Dienstname<input name=name required maxlength=80 value="{escape(data['name'])}"></label>
    <label>Container-ID<input name=ct type=number min=100 max=999999999 required
    value="{data['ct']}" {'readonly' if s else ''}></label>
    <label>SSH-Ziel (Benutzer@Adresse)<input name=target required
    placeholder="updates@192.168.1.101" value="{escape(data['target'])}"></label>
    <label>SSH-Port<input type=number name=port min=1 max=65535 required value="{data['port']}"></label>
    {command_editor(data["command"])}
    <label>Intervall in Stunden · 0 für manuell
    <input name=hours type=number min=0 max=8760 required value="{data['hours']}"></label>
    <p>Der erste automatische Lauf startet nach dem gewählten Intervall.</p>
    <button>Speichern</button></form>"""


def dashboard(db):
    rows = db.execute("""SELECT s.*,r.status,r.started,
        (SELECT max(finished) FROM runs WHERE service=s.id AND status='Erfolgreich') AS success
        FROM services s LEFT JOIN runs r ON r.id=(
        SELECT max(id) FROM runs WHERE service=s.id)
        ORDER BY s.name COLLATE NOCASE""").fetchall()
    html = f"""<header><h1>Dienste <small>{len(rows)}</small></h1>
    <a class=primary href="/new">+ Dienst hinzufügen</a></header>"""
    if not rows:
        return html + "<article>Noch keine Dienste eingerichtet. <a href='/anleitung'>Ersten LXC verbinden →</a></article>"
    for s in rows:
        sid = s["id"]
        status = s["status"] or "Noch kein Lauf"
        busy = status in ("Wartet", "Läuft")
        schedule = f"Alle {s['hours']} Std." if s["hours"] else "Manuell"
        html += f"""<article><header><h2>{escape(s['name'])} <small>LXC {s['ct']}</small> <small>{escape(s['target']) or 'SSH-Ziel fehlt'} · Port {s['port']}</small></h2>
        <b class="{status}">{status}</b></header>
        <section><div>Letzter Erfolg<strong>{stamp(s['success'])}</strong></div>
        <div>Letzter Start<strong>{stamp(s['started'])}</strong></div>
        <div>Nächster Lauf · {schedule}<strong>{stamp(s['due'])}</strong></div></section>
        <footer><a href="/logs/{sid}">Protokolle</a><a href="/edit/{sid}">Bearbeiten</a>
        {form_start('run',sid)}<button {'disabled' if busy or not s["target"] else ''}>Jetzt starten</button></form>
        </footer></article>"""
    return html


BASE = Path(__file__).resolve().parent
UPDATE_STATUS = Path("/run/pve-center-status.json")


def system_status():
    try:
        data = json.loads(UPDATE_STATUS.read_text())
        if data["busy"] and time.time() - data["at"] > 245:
            return {"message": "Zeitlimit erreicht. Bitte erneut prüfen."}
        return data
    except FileNotFoundError:
        return {"message": "Noch keine Prüfung seit dem Systemstart."}


def system_page():
    info = system_status()
    current = (BASE / "REVISION").read_text().strip() if (BASE / "REVISION").exists() else "lokal"
    latest = info.get("latest")
    body = f"""<h1>System</h1><article><h2>Update-Center</h2>
    <p>Installiert · <code>{escape(current[:12])}</code></p>
    <p>{escape(info['message'])}</p>"""
    if info.get("busy"):
        return body + '<p>Nach dem Neustart erneut anmelden.</p></article>'
    if latest and latest != current:
        body += f"""<p><a href="https://github.com/Buggenbrood/pve-update-center/commit/{latest}">
        main · {latest[:12]}</a></p>
        <p>Die Installation startet das Update-Center neu und beendet deine Sitzung.</p>"""
    body += '<footer>'
    for action, label in [("check", "Nach Updates suchen"), (latest, "Update installieren")]:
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
  button.textContent = 'Kopieren';
  button.setAttribute('aria-live', 'polite');
  box.append(button, block);
  box.addEventListener('click', async event => {
    if (button.disabled || (event.target !== button && !getSelection().isCollapsed)) return;
    const value = block.textContent;
    clearTimeout(pending.get(button));
    try {
      await navigator.clipboard.writeText(value);
      if (value !== block.textContent) return;
      button.textContent = '✓ Kopiert';
    } catch {
      const selection = getSelection();
      selection.selectAllChildren(block);
      let copied = false;
      try { copied = document.execCommand('copy'); } catch {}
      if (copied) selection.removeAllRanges();
      button.textContent = copied ? '✓ Kopiert' : 'Markiert · Strg/Cmd + C';
    }
    pending.set(button, setTimeout(() => button.textContent = 'Kopieren', 2200));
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
  error.textContent = !validIP ? 'Bitte die IPv4-Adresse des Ziel-LXC eingeben.' :
    !validPort ? 'Bitte einen Port von 1 bis 65535 eingeben.' : '';
  ip.setAttribute('aria-invalid', String(!validIP && !!address));
  port.setAttribute('aria-invalid', String(!validPort));
  command.textContent = valid ? template.replace('ZIELADRESSE', host) : 'Bitte zuerst die Zieladresse prüfen.';
  document.querySelector('#ssh-target').textContent = valid ? 'updates@' + address : '–';
  document.querySelector('#ssh-port').textContent = validPort ? port.value : '–';
  for (const block of [command, document.querySelector('#ssh-target')]) {
    const button = block.previousElementSibling;
    button.disabled = !valid;
    button.textContent = 'Kopieren';
  }
}
ip.addEventListener('input', updateTarget);
port.addEventListener('input', updateTarget);
updateTarget();
'''
GUIDE_HASH = base64.b64encode(hashlib.sha256(GUIDE_JS.encode()).digest()).decode()


def guide():
    try:
        parts = PUBLIC_KEY.read_text().split()
    except (OSError, UnicodeError):
        parts = []
    key = "cat /etc/pve-update-center/id_ed25519.pub"
    hint = "Führe diesen Befehl als root im Management-LXC aus und kopiere die Ausgabe."
    if len(parts) >= 2 and parts[0] == "ssh-ed25519" and re.fullmatch(r"[A-Za-z0-9+/]+=*", parts[1]):
        key = " ".join(parts[:2])
        hint = "Kopiere den öffentlichen Schlüssel deines Update-Centers."
    return f"""<main class="guide">
    <h1>LXC-Container hinzufügen</h1>
    <p>Öffne in Proxmox die Konsolen beider Container als root. Die Farben zeigen,
    wo du den jeweiligen Schritt ausführst. Klicke auf einen Codeblock, um ihn zu kopieren.</p>
    <div class="legend"><span class="target">Ziel-LXC · Dienst</span>
    <span class="management">Management-LXC · Update-Center</span></div>

    <article class="target"><small>1 · Ziel-LXC</small><h2>SSH und Benutzer vorbereiten</h2>
    <p>Prüfe Hostname und IPv4-Adresse. Notiere dir die Adresse für Schritt 5.</p>
    <pre>hostname
ip -4 -brief address</pre>
    <p>Installiere bei Bedarf den SSH-Server. Erlaube den Zugriff auf den SSH-Port aus dem Verwaltungsnetz.</p>
    <pre>apt-get update &amp;&amp; apt-get install -y openssh-server
systemctl enable --now ssh</pre>
    <p>Dieses Debian-Beispiel nutzt das Konto <code>updates</code>. Lege es an, falls es noch fehlt.</p>
    <pre>adduser --disabled-password --gecos "" updates</pre></article>

    <article class="management"><small>2 · Management-LXC</small><h2>Öffentlichen Schlüssel abrufen</h2>
    <p>{hint} Bewahre die Zeile für Schritt 3 auf. Sie beginnt mit <code>ssh-ed25519</code>.
    Der private Schlüssel bleibt im Management-LXC.</p>
    <pre>{escape(key)}</pre></article>

    <article class="target"><small>3 · Ziel-LXC</small><h2>Anmeldung per Schlüssel erlauben</h2>
    <p>Führe den Block aus. Sobald die Abfrage erscheint, kopiere den öffentlichen Schlüssel
    aus Schritt 2 erneut und füge ihn ein. Bestätige mit Enter. Vorhandene Schlüssel bleiben erhalten.</p>
    <pre>install -d -m 700 -o updates -g updates /home/updates/.ssh
runuser -u updates -- bash -c '
read -rp "Öffentlicher Schlüssel: " key
umask 077
printf "\\nrestrict %s\\n" "$key" &gt;&gt; /home/updates/.ssh/authorized_keys
chmod 600 /home/updates/.ssh/authorized_keys'</pre></article>

    <article class="target"><small>4 · Ziel-LXC</small><h2>Hostschlüssel anzeigen</h2>
    <p>Lass die Ausgabe in der Proxmox-Konsole für Schritt 5 geöffnet.
    Dieser Schlüssel bestätigt die Identität des Zielcontainers.</p>
    <pre>cat /etc/ssh/ssh_host_ed25519_key.pub</pre></article>

    <article class="management"><small>5 · Management-LXC</small><h2>Hostschlüssel hinterlegen</h2>
    <p>Trage die IPv4-Adresse aus Schritt 1 ein. Der Befehl und das SSH-Ziel in Schritt 6 passen sich an.</p>
    <div class="address"><label>Ziel-IP<input id="target-ip" placeholder="192.168.1.101"
    autocomplete="off" inputmode="decimal" aria-describedby="target-error"></label>
    <label>SSH-Port<input id="target-port" value="22" inputmode="numeric" aria-describedby="target-error"></label></div>
    <div id="target-error" role="status"></div>
    <p>Kopiere und starte den gesamten Block in der Bash-Konsole. Bei der Abfrage
    <strong>Hostschlüssel</strong> füge die vollständige Ausgabe aus Schritt 4 ein und drücke Enter.</p>
    <pre id="host-command">read -rp "Hostschlüssel: " hostkey &amp;&amp;
printf '\\n%s %s\\n' 'ZIELADRESSE' "$hostkey" &gt;&gt; /etc/pve-update-center/known_hosts</pre>
    <noscript>Aktiviere JavaScript, um den Befehl mit deiner Adresse zu erstellen und zu kopieren.</noscript></article>

    <article class="management"><small>6 · Management-LXC · Dashboard</small><h2>Dienst eintragen und testen</h2>
    <p>Öffne das Formular und passe Name und CT-ID an. <strong>Das SSH-Ziel bestimmt,
    wo Befehle laufen.</strong> Die Container-ID dient nur der Anzeige.</p>
    <dl><dt>Dienstname</dt><dd>Webserver</dd><dt>Container-ID</dt><dd>101</dd>
    <dt>SSH-Ziel</dt><dd><pre id="ssh-target">–</pre></dd><dt>SSH-Port</dt><dd id="ssh-port">22</dd>
    <dt>Update-Methode</dt><dd>Eigener Update-Befehl</dd>
    <dt>Befehl im Container</dt><dd><pre>id &amp;&amp; hostname</pre></dd>
    <dt>Intervall in Stunden</dt><dd>0 · manuell</dd></dl>
    <a class="primary" href="/new" target="_blank" rel="noopener">+ Dienst hinzufügen ↗</a>
    <p>Wähle <strong>Speichern</strong>, dann <strong>Jetzt starten</strong>. Öffne unter
    <strong>Protokolle</strong> den neuesten Lauf. Prüfe, ob Exit-Code 0, Benutzer
    <code>updates</code> und der erwartete Hostname erscheinen.</p></article>

    <article class="target" id="apt"><small>7 · Ziel-LXC · Optional</small><h2>Update-Befehl freigeben</h2>
    <p>Wähle die passende Freigabe. Die Methoden können unabhängig voneinander eingerichtet werden.</p>
    <h3 id="community">Community Scripts · Anwendung aktualisieren</h3>
    <p>Für einen mit Community Scripts eingerichteten LXC mit ausführbarem
    <code>/usr/bin/update</code>. Führe diesen Block einmal als root im Ziel-LXC aus.
    Er erstellt den Helfer <code>pve-center-community</code> und die gleichnamige sudo-Regel
    für den Benutzer <code>updates</code>. Die Einrichtung startet kein Update.</p>
    <p>Das Update-Skript kann als root weiteren Code herunterladen. Verwende die Freigabe
    nur für vertrauenswürdige Installationen. Bei einem bereits vorhandenen SSH-Zugang als root
    entfällt dieser Schritt.</p>
    <pre>{escape(COMMUNITY_SETUP)}</pre>
    <h3 id="debian">Debian · Systempakete aktualisieren</h3>
    <p>Führe diesen Block einmal als <strong>root in der Konsole des Ziel-LXC</strong> aus.
    Er installiert bei Bedarf sudo und erlaubt dem Konto <code>updates</code>, ausschließlich
    das angegebene Update-Skript ohne Argumente als root aufzurufen. Er ersetzt die Dateien
    <code>pve-center-upgrade</code> unter /usr/local/sbin und /etc/sudoers.d.
    Die Einrichtung startet noch kein Upgrade.</p>
    <pre>{escape(APT_SETUP)}</pre>
    <h3 id="docker">Docker Compose</h3>
    <p>Für laufende Compose-Projekte mit Registry-Images und aktuellem Docker Compose v2.
    Führe diesen Block als root im Ziel-LXC aus. Die Freigabe gilt für das Konto
    <code>updates</code>. Der Block installiert den Helfer und startet noch kein Update.</p>
    <pre>{escape(DOCKER_SETUP)}</pre>
    <p>Öffne anschließend die Projektliste als root. Trage je Zeile das absolute Verzeichnis
    eines Projekts mit eigener Compose-Datei ein. Nutze nur vertrauenswürdige Projekte,
    deren Konfiguration, .env und Verzeichnisse für das SSH-Konto nicht beschreibbar sind.</p>
    <pre>editor /etc/pve-center-compose.list</pre>
    <p>Beispiel für einen Eintrag in dieser Datei</p><pre>/opt/stacks/cloud</pre>
    <p>Compose ersetzt geänderte Container. Nach erfolgreichem Start entfernt der Helfer
    ungenutzte, ungetaggte Vorgänger-Images. Nur wenn die Projektdatei vollständig ist,
    kannst du vor den Pfad <code>remove-orphans </code> setzen. Dadurch löscht Compose
    auch nicht mehr definierte Container desselben Projekts. Daten in deren beschreibbarer
    Schicht gehen verloren. Sichere persistente Daten vor dem ersten Lauf.</p>
    <h3 id="combined">APT + Docker Compose</h3>
    <p>Richte beide Freigaben ein. Erst wenn APT erfolgreich war, startet Docker Compose.</p>
    <p>Prüfe, dass die Einrichtung ohne Fehler endet.</p></article>
    <article class="management"><small>8 · Management-LXC · Dashboard</small>
    <h2>Updates aktivieren</h2><p>Wähle unter
    <strong>Bearbeiten → Update-Methode</strong> die passende Option. Der Befehl wird automatisch hinterlegt.</p>
    <h3>Community Scripts</h3>
    <pre>update</pre>
    <p>Das Update-Center setzt <code>PHS_SILENT=1</code>. Manche Anwendungen benötigen
    trotzdem Eingaben. Prüfe deshalb den ersten Lauf und die installierte Version,
    bevor du einen Zeitplan aktivierst.</p>
    <h3>Docker Compose oder APT + Docker Compose</h3>
    <p>Wähle die kombinierte Methode für Systempakete und Anwendungen in einem Lauf.
    Für getrennte Zeitpläne lege zwei Dienste mit derselben CT-ID an.</p>
    <h3>APT · Debian-Paketupdates</h3>
    <pre>sudo -n /usr/local/sbin/pve-center-upgrade</pre>
    <p>Prüfe dein Backup. Speichere zunächst mit Intervall 0 und wähle <strong>Jetzt starten</strong>.
    Dabei können Dienste neu starten. Prüfe das Protokoll.
    Mit Intervall 24 startet der erste automatische Lauf 24 Stunden nach dem Speichern.</p></article>
    <article><h2>Wenn der Test fehlschlägt</h2>
    <details><summary>APT · Could not open lock file (13: Permission denied)</summary>
    <p>Dem SSH-Benutzer fehlen Schreibrechte. Richte die <a href="#apt">Freigabe aus Schritt 7</a>
    ein und ersetze den bisherigen APT-Befehl. Lösche keine Sperrdateien.</p></details>
    <details><summary>Permission denied (publickey)</summary><p>Prüfe Benutzername,
    Dateirechte und den öffentlichen Schlüssel in authorized_keys aus Schritt 3.</p></details>
    <details><summary>Host key verification failed</summary><p>Vergleiche Adresse,
    Port und Hostschlüssel mit Schritt 4 und 5. Prüfe einen geänderten Schlüssel zuerst
    über die Proxmox-Konsole des Zielcontainers.</p></details>
    <details><summary>Connection refused oder Zeitüberschreitung</summary><p>Prüfe,
    ob der Ziel-LXC läuft, die Adresse stimmt und der SSH-Port erreichbar ist.
    Im Ziel-LXC zeigt <code>systemctl status ssh</code> den Dienststatus.</p></details>
    </article></main><script type="text/javascript">{GUIDE_JS}</script>"""


def page(db, path):
    if path == "/":
        body = dashboard(db)
    elif path == "/anleitung":
        body = guide()
    elif path == "/system":
        body = system_page()
    elif path == "/new":
        body = "<h1>Dienst hinzufügen</h1><article>" + editor() + "</article>"
    else:
        match = re.fullmatch(r"/(logs|edit|run)/([0-9]{1,18})", path)
        if not match:
            return None
        mode, sid = match.groups()
        if mode == "run":
            r = db.execute("SELECT * FROM runs WHERE id=?", (sid,)).fetchone()
            if not r:
                return None
            body = f"""<a href="/logs/{r['service']}">← Alle Läufe</a>
            <h1>Lauf #{sid} · {r['status']}</h1>
            {stamp(r['started'])} bis {stamp(r['finished'])} · Exit-Code {r['code'] if r['code'] is not None else '–'}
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
                body += "".join(f"""<p><a href="/run/{r['id']}">#{r['id']} · {stamp(r['started'])} · {r['status']} →</a></p>""" for r in runs) or "Noch keine Läufe."
            body += "</article>"
    refresh = '<meta http-equiv="refresh" content="15">' if path == "/" else ""
    if path == "/system" and system_status().get("busy"):
        refresh = '<meta http-equiv="refresh" content="4">'
    return f"""<!doctype html><html lang=de><meta charset=utf-8>
    <meta name=viewport content="width=device-width, initial-scale=1">{refresh}
    <title>PVE Update-Center</title><style>{STYLE}</style>
    <nav><a href="/">▦ &nbsp; PVE Update-Center</a> <a href="/anleitung">Anleitung</a> <a href="/system">System</a> <form method="post" action="/logout"><input type="hidden" name="token" value="{TOKEN}"><button>Abmelden</button></form></nav>{body}</html>"""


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
    message = '<p role="alert">Benutzername oder Passwort ist falsch.</p>' if error else ""
    return f"""<!doctype html><html lang="de"><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <title>Anmelden · PVE Update-Center</title><style>{STYLE}</style>
    <main class="login"><article><div class="brand">▦ &nbsp; PVE Update-Center</div>
    <h1>Anmelden</h1>{message}
    <form method="post" action="/login">
    <label>Benutzername<input name="username" autocomplete="username" required autofocus></label>
    <label>Passwort<input type="password" name="password" autocomplete="current-password" required></label>
    <button>Anmelden</button></form></article></main></html>"""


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
                    return self.send_error(503, "Update-Dienst nicht erreichbar")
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
            self.send_error(409, "Name vergeben oder Lauf bereits geplant")
        except (ValueError, KeyError, OverflowError):
            self.send_error(400, "Eingaben pruefen")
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
        raise SystemExit("Mindestens 16 Zeichen erforderlich")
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
