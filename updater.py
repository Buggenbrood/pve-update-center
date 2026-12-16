"""One fixed-purpose request per systemd socket activation."""
import fcntl
import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
import time
from pathlib import Path

BASE = Path("/opt/pve-update-center")
CONFIG = Path("/etc/pve-update-center")
CURRENT = BASE / "current"
STATUS = Path("/run/pve-center-status.json")
FILES = ("center.py", "style.css", "test_center.py", "README.md")
SHA = re.compile("[0-9a-f]{40}")


class UpdateError(Exception):
    pass


def report(message, latest="", busy=False):
    tmp = STATUS.with_suffix(".tmp")
    tmp.write_text(json.dumps(dict(message=message, latest=latest, busy=busy, at=time.time())))
    tmp.replace(STATUS)


def github(path, raw=False):
    token = CONFIG / "github.token"
    headers = {"User-Agent": "pve-update-center", "Accept": "application/vnd.github.raw+json"
               if raw else "application/vnd.github+json"}
    if token.is_file():
        headers["Authorization"] = "Bearer " + token.read_text().strip()
    conn = http.client.HTTPSConnection("api.github.com", timeout=15)
    try:
        conn.request("GET", "/repos/Buggenbrood/pve-update-center/" + path, headers=headers)
        response = conn.getresponse()
        if response.status != 200:
            raise UpdateError(f"GitHub HTTP {response.status} · Token und Leserechte prüfen.")
        data = response.read(2_000_001)
        if not data or len(data) > 2_000_000:
            raise UpdateError("Unerwartete Dateigröße.")
        return data
    finally:
        conn.close()


def switch(target):
    link = BASE / ".next"
    link.unlink(missing_ok=True)
    link.symlink_to(target)
    link.replace(CURRENT)


def restart():
    subprocess.run(["systemctl", "restart", "pve-update-center.service"], check=True, timeout=30)
    address = next(line.split("=", 1)[1] for line in Path("/etc/pve-update-center.env")
                   .read_text().splitlines() if line.startswith("CENTER_IP="))
    for _ in range(15):
        result = subprocess.run(["curl", "--noproxy", "*", "--cacert", str(CONFIG / "https.crt"),
                                 "--max-time", "2", "-fs", f"https://{address}:8787/"],
                                stdout=subprocess.PIPE)
        if result.returncode == 0 and b'action="/login"' in result.stdout:
            return
        time.sleep(1)
    raise UpdateError("HTTPS-Startprüfung fehlgeschlagen.")


def activate(stage):
    old = CURRENT.resolve(strict=True)
    with (BASE / "update.lock").open() as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UpdateError("Ein Dienst wird aktualisiert. Später erneut versuchen.")
        switch(stage)
        try:
            restart()
        except Exception:
            switch(old)
            restart()
            raise UpdateError("Start fehlgeschlagen. Vorherige Programmversion wiederhergestellt.")


def update(action):
    latest = json.loads(github("commits/main"))["sha"]
    if not SHA.fullmatch(latest):
        raise UpdateError("Ungültige GitHub-Version.")
    if latest == (CURRENT / "REVISION").read_text().strip():
        return report("Das Update-Center ist aktuell.", latest)
    if action == "check":
        return report("Eine neue Version ist verfügbar.", latest)
    if action != latest:
        return report("main hat sich geändert. Bitte erneut prüfen.")
    stage = Path(tempfile.mkdtemp(dir=BASE, prefix="release-"))
    try:
        for name in FILES:
            (stage / name).write_bytes(github(f"contents/{name}?ref={latest}", raw=True))
        (stage / "REVISION").write_text(latest)
        stage.chmod(0o755)
        # Never execute downloaded code as root.
        subprocess.run(["/usr/bin/python3", "-B", "-m", "unittest", "-q", "test_center"],
                       cwd=stage, user="nobody", group="nogroup", extra_groups=[],
                       env={"PATH": "/usr/bin:/bin"}, timeout=30, check=True)
        activate(stage)
        report("Update erfolgreich installiert.", latest)
    finally:
        if CURRENT.resolve() != stage:
            shutil.rmtree(stage)


def main():
    with socket.socket(fileno=3) as listener, listener.accept()[0] as client:
        client.settimeout(4)
        action = client.makefile("rb").readline(48).strip().decode("ascii")
        if action != "check" and not SHA.fullmatch(action):
            return
        report("Prüfe GitHub …" if action == "check" else "Installation läuft …", busy=True)
        client.sendall(b"OK")
    try:
        update(action)
    except UpdateError as error:
        report(str(error))
    except Exception:
        report("Aktualisierung fehlgeschlagen. Siehe journalctl -u pve-center-updater.")
        raise


if __name__ == "__main__":
    main()
