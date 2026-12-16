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


def ssh_args(job):
    return [SSH, "-F", "/dev/null", "-T", "-oBatchMode=yes",
            "-oStrictHostKeyChecking=yes", "-oUserKnownHostsFile=/etc/pve-update-center/known_hosts",
            "-oGlobalKnownHostsFile=/dev/null", "-oIdentitiesOnly=yes", "-oConnectTimeout=15",
            "-i", "/etc/pve-update-center/id_ed25519", "-p", str(job["port"]),
            "--", job["target"], job["command"]]


def change(db, form):
    db.execute("BEGIN IMMEDIATE")
    try:
        action = form["action"]
        if action in ("add", "edit"):
            name, cmd = form["name"].strip(), form["command"].strip()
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
    <label>Befehl im Container<textarea required name=command maxlength=4096 rows=4
    placeholder="id &amp;&amp; hostname">{escape(data['command'])}</textarea></label>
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
    <p>Du verbindest einen laufenden Container als Dienst. Öffne in Proxmox je eine
    Konsole für den Management-LXC mit dem Update-Center und für den Ziel-LXC.
    Führe die Einrichtung als root im jeweils angegebenen Container aus.</p>
    <p>Das Beispiel nutzt Debian, CT 101 und die Adresse <code>192.168.1.101</code>.
    Ersetze die Beispielwerte durch deine eigenen. <strong>Das SSH-Ziel bestimmt,
    wo Befehle laufen. Die Container-ID dient nur der Anzeige.</strong></p>
    <article><small>1 · Ziel-LXC</small><h2>SSH und Benutzer vorbereiten</h2>
    <p>Prüfe Hostname und IPv4-Adresse. Installiere den SSH-Server, falls er fehlt.
    Erlaube den SSH-Zugriff vom Management-LXC auf den Zielport.</p>
    <pre>hostname
    ip -4 -brief address
    apt-get update &amp;&amp; apt-get install -y openssh-server
    systemctl enable --now ssh</pre>
    <p>Lege für dieses Beispiel einen eigenen Benutzer an. Falls du bereits ein
    passendes Konto hast, überspringe diesen Befehl und passe Benutzername,
    Gruppe und Home-Verzeichnis in den nächsten Schritten an.</p>
    <pre>adduser --disabled-password --gecos "" updates</pre></article>
    <article><small>2 · Management-LXC → Ziel-LXC</small><h2>Anmeldung per Schlüssel erlauben</h2>
    <p>{hint} Die Zeile beginnt mit <code>ssh-ed25519</code>.
    Der private Schlüssel bleibt im Management-LXC.</p>
    <pre>{escape(key)}</pre>
    <p>Führe diesen Block im <strong>Ziel-LXC</strong> aus. Füge bei der Abfrage die
    kopierte Zeile ein und drücke Enter. Vorhandene Schlüssel bleiben erhalten.</p>
    <pre>install -d -m 700 -o updates -g updates /home/updates/.ssh
    runuser -u updates -- bash -c '
    read -rp "Öffentlicher Schlüssel: " key
    umask 077
    printf "\\nrestrict %s\\n" "$key" &gt;&gt; /home/updates/.ssh/authorized_keys
    chmod 600 /home/updates/.ssh/authorized_keys'</pre></article>
    <article><small>3 · Ziel-LXC → Management-LXC</small><h2>Identität des Zielcontainers bestätigen</h2>
    <p>Lies über die Proxmox-Konsole des <strong>Ziel-LXC</strong> seinen öffentlichen
    Hostschlüssel aus. Kopiere die vollständige Ausgabe. Das ist ein anderer Schlüssel als in Schritt 2.</p>
    <pre>cat /etc/ssh/ssh_host_ed25519_key.pub</pre>
    <p>Führe im <strong>Management-LXC</strong> die folgenden Zeilen einzeln aus.
    Füge bei der Abfrage den Hostschlüssel ein. Ersetze die IP durch genau die Adresse,
    die du im Formular verwenden wirst. Für Port 2222 wäre das erste Feld
    <code>[192.168.1.101]:2222</code>.</p>
    <pre>read -rp "Hostschlüssel: " hostkey
    printf '\\n%s %s\\n' '192.168.1.101' "$hostkey" &gt;&gt; /etc/pve-update-center/known_hosts</pre></article>
    <article><small>4 · Update-Center</small><h2>Dienst eintragen</h2>
    <p>Öffne das Formular und starte mit einem Befehl, der nur Benutzer und Hostname ausgibt.</p>
    <dl><dt>Dienstname</dt><dd>Webserver</dd><dt>Container-ID</dt><dd>101</dd>
    <dt>SSH-Ziel</dt><dd>updates@192.168.1.101</dd><dt>SSH-Port</dt><dd>22</dd>
    <dt>Befehl im Container</dt><dd><code>id &amp;&amp; hostname</code></dd>
    <dt>Intervall in Stunden</dt><dd>0 · manuell</dd></dl>
    <a class="primary" href="/new">+ Dienst hinzufügen</a></article>
    <article><small>5 · Dashboard</small><h2>Verbindung testen und Zeitplan aktivieren</h2>
    <p>Wähle <strong>Speichern</strong>, dann <strong>Jetzt starten</strong>. Öffne unter
    <strong>Protokolle</strong> den neuesten Lauf. Prüfe, ob Exit-Code 0, Benutzer
    <code>updates</code> und der erwartete Hostname erscheinen.</p>
    <p>Der Benutzer <code>updates</code> hat keine Administratorrechte. Für Debian-Paketupdates
    richte zunächst die folgende Freigabe ein.</p></article>
    <article id="apt"><small>6 · Ziel-LXC · Optional</small><h2>Debian-Paketupdates erlauben</h2>
    <p>Führe diesen Block einmal als <strong>root in der Konsole des Ziel-LXC</strong> aus.
    Er installiert bei Bedarf sudo und erlaubt dem Konto <code>updates</code>, ausschließlich
    das angegebene Update-Skript ohne Argumente als root aufzurufen. Er ersetzt die Dateien
    <code>pve-center-upgrade</code> unter /usr/local/sbin und /etc/sudoers.d.
    Die Einrichtung startet noch kein Upgrade.</p>
    <pre>{escape(APT_SETUP)}</pre>
    <p>Prüfe, dass die Einrichtung ohne Fehler endet. Trage dann unter
    <strong>Bearbeiten → Befehl im Container</strong> diese eine Zeile ein:</p>
    <pre>sudo -n /usr/local/sbin/pve-center-upgrade</pre>
    <p>Prüfe dein Backup. Speichere zunächst mit Intervall 0 und wähle <strong>Jetzt starten</strong>.
    Dabei werden Pakete aktualisiert und Dienste können neu starten. Prüfe das Protokoll.
    Mit Intervall 24 startet der erste automatische Lauf 24 Stunden nach dem Speichern.</p></article>
    <article><h2>Wenn der Test fehlschlägt</h2>
    <details><summary>APT · Could not open lock file (13: Permission denied)</summary>
    <p>Dem SSH-Benutzer fehlen Schreibrechte. Richte die <a href="#apt">Freigabe aus Schritt 6</a>
    ein und ersetze den bisherigen APT-Befehl. Lösche keine Sperrdateien.</p></details>
    <details><summary>Permission denied (publickey)</summary><p>Prüfe Benutzername,
    Dateirechte und den öffentlichen Schlüssel in authorized_keys aus Schritt 2.</p></details>
    <details><summary>Host key verification failed</summary><p>Vergleiche Adresse,
    Port und Hostschlüssel mit Schritt 3. Prüfe einen geänderten Schlüssel zuerst
    über die Proxmox-Konsole des Zielcontainers.</p></details>
    <details><summary>Connection refused oder Zeitüberschreitung</summary><p>Prüfe,
    ob der Ziel-LXC läuft, die Adresse stimmt und der SSH-Port erreichbar ist.
    Im Ziel-LXC zeigt <code>systemctl status ssh</code> den Dienststatus.</p></details>
    </article></main>"""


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
                         "default-src 'none'; style-src 'unsafe-inline'; frame-ancestors 'none'; form-action 'self'")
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
