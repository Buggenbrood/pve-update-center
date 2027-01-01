import sqlite3
import tempfile
import unittest
from pathlib import Path
import center as c


class CenterTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(":memory:", isolation_level=None)
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        c.initialize(self.db)
        self.form = dict(action="add", name="Web", hours="24", ct="101", target="updates@web.lan", port="22", command="echo foo")
        c.change(self.db, self.form)

    def test_schedule(self):
        self.assertIsNone(c.claim(self.db))
        self.db.execute("UPDATE services SET due=1")
        job = c.claim(self.db)
        self.assertEqual(job["ct"], 101)
        with self.assertRaises(sqlite3.IntegrityError):
            c.change(self.db, dict(action="run", id="1"))
        c.initialize(self.db)
        self.assertIn("Interrupted", c.page(self.db, "/"))
        self.assertIsNone(c.claim(self.db))

    def test_execution(self):
        with tempfile.TemporaryDirectory() as tmp:
            old = c.SSH
            self.addCleanup(setattr, c, "SSH", old)
            c.SSH = str(Path(tmp) / "ssh")
            for code in (0, 7):
                Path(c.SSH).write_text('#!/bin/sh\necho "$@"\necho "<bad>" >&2\nexit %s\n' % code)
                Path(c.SSH).chmod(0o700)
                c.change(self.db, dict(action="run", id="1"))
                c.execute(self.db, c.claim(self.db))
                run = self.db.execute("SELECT * FROM runs ORDER BY id DESC").fetchone()
                self.assertEqual(run["code"], code)
                self.assertIn("-p 22 -- updates@web.lan echo foo", run["output"])
            self.assertIn("&lt;bad&gt;", c.page(self.db, "/run/2"))
            self.assertIn("Failed", c.page(self.db, "/"))
            self.assertNotIn("Last success<strong>–", c.page(self.db, "/"))

    def test_editor(self):
        with self.assertRaises(ValueError):
            c.change(self.db, dict(self.form, ct="101; ls"))
        c.change(self.db, dict(self.form, action="edit", id="1", hours="0", name="<Web>"))
        self.assertIn("&lt;Web&gt;", c.page(self.db, "/edit/1"))
        self.assertIn("Manual", c.page(self.db, "/"))

    def test_http(self):
        import io
        from unittest.mock import patch
        with tempfile.TemporaryDirectory() as tmp, patch.object(c, "DB", Path(tmp)/"db"), patch.object(c, "PASSWORD", b"abc", create=True):
            db = c.connect()
            c.initialize(db)
            db.close()
            def request(method="GET", path="/", body="", cookie=""):
                class Connection:
                    output = io.BytesIO()
                    sendall = output.write

                    def makefile(self, *args):
                        headers = f"Cookie: {cookie}\r\n"
                        return io.BytesIO((f"{method} {path} HTTP/1.0\r\nHost: localhost:8787\r\n{headers}Content-Length: {len(body)}\r\n\r\n"+body).encode())
                c.Handler(Connection(), ("local", 0), None)
                return Connection.output.getvalue()
            self.assertIn(b"303 See Other", request(path="/guide"))
            start = request()
            self.assertIn(b'action="/login"', start)
            self.assertNotIn(b"WWW-Authenticate", start)
            self.assertIn(b"303 See Other", request(path="/logs/1"))
            wrong = request("POST", "/login", "username=admin&password=no")
            self.assertIn(b"403 Forbidden", wrong)
            self.assertNotIn(b"Set-Cookie", wrong)
            login = request("POST", "/login", "username=admin&password=abc")
            self.assertIn(b"HttpOnly; SameSite=Strict", login)
            cookie = login.split(b"Set-Cookie: ")[1].split(b";")[0].decode()
            self.assertIn(b"Target LXC", request(path="/guide", cookie=cookie))
            fields = "action=add&name=Example&ct=123&target=updates@web.lan&port=22&command=true&hours=0"
            self.assertIn(b"403 Forbidden", request("POST", body=fields, cookie=cookie))
            fields += "&token=" + c.TOKEN
            self.assertIn(b"403 Forbidden", request("POST", body=fields))
            self.assertIn(b"303 See Other", request("POST", body=fields, cookie=cookie))
            self.assertIn(b"Example", request(cookie=cookie))
            self.assertIn(b"303 See Other", request(path="/system"))
            with patch.object(c, "system_status", return_value={"message": "Test", "latest": "b"*40}):
                self.assertIn(b"Install update", request(path="/system", cookie=cookie))
            with patch.object(c, "request_update") as update:
                self.assertIn(b"403 Forbidden", request("POST", "/system", "action=check", cookie))
                update.assert_not_called()
                response = request("POST", "/system", "action=check&token="+c.TOKEN, cookie)
                self.assertIn(b"Location: /system", response)
                update.assert_called_once_with("check")
            logout = request("POST", "/logout", "token="+c.TOKEN, cookie)
            self.assertIn(b"Max-Age=0", logout)
            self.assertNotIn(b"Example", request(cookie=cookie))
            c.sessions["expired"] = 0
            self.assertIn(b'Sign in', request(cookie=c.cookie_name+"=expired"))

    def test_target_snapshot(self):
        for target in ("-oProxyCommand=x", "user@host;ls", "user@host extra"):
            with self.assertRaises(ValueError):
                c.change(self.db, dict(self.form, target=target))
        c.change(self.db, dict(action="run", id="1"))
        c.change(self.db, dict(self.form, action="edit", id="1", target="new@other", port="2222"))
        args = c.ssh_args(c.claim(self.db))
        self.assertIn("-oStrictHostKeyChecking=yes", args)
        self.assertEqual(args[-4:], ["22", "--", "updates@web.lan", "echo foo"])

    def test_guide(self):
        from unittest.mock import patch
        for path in ("/", "/new", "/edit/1"):
            self.assertIn('href="/guide"', c.page(self.db, path))
        with tempfile.TemporaryDirectory() as tmp, patch.object(c, "PUBLIC_KEY", Path(tmp)/"id_ed25519.pub"):
            self.assertIn("cat /etc/pve-update-center/id_ed25519.pub", c.guide())
            c.PUBLIC_KEY.write_text("ssh-ed25519 AAAAtest example<script>")
            html = c.page(self.db, "/guide")
            self.assertIn("ssh-ed25519 AAAAtest", html)
            self.assertNotIn("<script>", html)
            self.assertIn("id &amp;&amp; hostname", html)
            self.assertIn("known_hosts", html)
            self.assertIn('href="/new"', html)

    def test_guide_one_liners(self):
        import html
        import re
        import subprocess
        blocks = re.findall(r"<pre\b[^>]*>(.*?)</pre>", c.guide(), re.S)
        self.assertTrue(blocks)
        for block in blocks:
            command = html.unescape(block)
            self.assertEqual(command.splitlines(), [command])
            subprocess.run(["bash", "-n", "-c", command], check=True)
        for script in (c.APT_SETUP, c.COMMUNITY_SETUP, c.DOCKER_SETUP):
            command = c.setup_command(script)
            self.assertTrue(command.endswith(" | sh"))
            restored = subprocess.check_output(["bash", "-c", command[:-5]], text=True)
            self.assertEqual(restored, script + "\n")

    def test_apt_guide(self):
        import subprocess
        import html
        page = c.page(self.db, "/guide")
        self.assertIn(html.escape(c.setup_command(c.APT_SETUP)), page)
        self.assertIn("sudo -n /usr/local/sbin/pve-center-upgrade", page)
        self.assertNotIn("apt-get", c.editor())
        subprocess.run(["sh", "-n"], input=c.APT_SETUP, text=True, check=True)
        for part in (c.APT_SETUP, c.APT_SETUP.split("<<'SCRIPT'")[1].split("\nSCRIPT")[0]):
            subprocess.run(["sh", "-n"], input=part.split("\n", 1)[1], text=True, check=True)

    def test_interactive_guide(self):
        import base64
        import hashlib
        import re
        page = c.page(self.db, "/guide")
        steps = re.findall(r'<article class="(target|management)"[^>]*><small>(.*?)</small>', page)
        self.assertEqual(len(steps), 8)
        for number, (kind, label) in enumerate(steps, 1):
            name = "Target LXC" if kind == "target" else "Management LXC"
            self.assertTrue(label.startswith(f"{number} · {name}"))
            self.assertEqual(label.count("LXC"), 1)
        script = re.search(r'<script [^>]+>(.*?)</script>', page, re.S).group(1)
        self.assertEqual(base64.b64encode(hashlib.sha256(script.encode()).digest()).decode(), c.GUIDE_HASH)
        self.assertIn('id="target-ip"', page)
        self.assertIn('id="host-command"', page)

    def test_community_scripts(self):
        import subprocess
        import html
        self.assertIn(html.escape(c.setup_command(c.COMMUNITY_SETUP)), c.guide())
        subprocess.run(["sh", "-n"], input=c.COMMUNITY_SETUP.split("\n", 1)[1],
                       text=True, check=True)
        for command in ("update --help", "apt-get update", "update && echo done"):
            self.assertEqual(c.remote_command({"command": command}), command)
        c.change(self.db, dict(self.form, action="edit", id="1", command="update"))
        self.db.execute("UPDATE services SET due=1")
        job = c.claim(self.db)
        self.assertIn("exec sudo -n " + c.COMMUNITY_HELPER, c.ssh_args(job)[-1])
        self.assertEqual(job["command"], "update")
        root = c.remote_command(dict(command="update", target="root@web.lan"))
        self.assertIn("PHS_SILENT=1", root)
        self.assertIn(root, c.COMMUNITY_SETUP)
        with tempfile.TemporaryDirectory() as tmp:
            fake = Path(tmp) / "update"
            fake.write_text('#!/bin/sh\necho "$PHS_SILENT"\nexit 9\n')
            fake.chmod(0o700)
            apt = Path(tmp) / "apt-get"
            command = (root.replace("/usr/bin/update", str(fake))
                       .replace("/usr/bin/apt-get", str(apt)).replace("cd /root", "cd /"))
            def run():
                return subprocess.run(["sh", "-c", command], capture_output=True, text=True)

            result = run()
            self.assertIn("Skipping OS", result.stdout)
            self.assertTrue(result.stdout.endswith("1\n"))
            self.assertEqual(result.returncode, 9)
            apt.write_text('#!/bin/sh\necho "$*"\n')
            apt.chmod(0o700)
            result = run()
            self.assertEqual(result.stdout.splitlines(), [
                "Updating target OS packages", "-o APT::Update::Error-Mode=any update",
                "-y upgrade", "Running Community Scripts", "1"])
            self.assertEqual(result.returncode, 9)
            for phase in ("update", "upgrade"):
                apt.write_text(f'#!/bin/sh\ncase "$*" in *{phase}) exit 42;; esac\n')
                result = run()
                self.assertEqual(result.returncode, 42)
                self.assertNotIn("Running Community Scripts", result.stdout)

    def test_command_selection(self):
        self.assertIn('value="custom" selected', c.page(self.db, "/new"))
        for key, (label, expected) in c.PRESETS.items():
            form = dict(self.form, name=label, method=key)
            del form["command"]
            c.change(self.db, form)
            c.change(self.db, dict(form, id="1", name="Web", action="edit", command="wrong"))
            page = c.page(self.db, "/edit/1")
            self.assertIn(f'value="{key}" selected', page)
            self.assertIn(label, page)
            self.assertEqual(self.db.execute("SELECT command FROM services WHERE id=1").fetchone()[0], expected)
        c.change(self.db, dict(self.form, id="1", action="edit", method="custom", command="echo a && echo b"))
        page = c.page(self.db, "/edit/1")
        self.assertIn('value="custom" selected', page)
        self.assertIn("echo a &amp;&amp; echo b", page)
        for method in ("unknown", "custom"):
            with self.assertRaises(ValueError):
                c.change(self.db, dict(self.form, method=method, command=" "))

    def test_compose_update(self):
        import subprocess
        import os
        import html
        self.assertIn(html.escape(c.setup_command(c.DOCKER_SETUP)), c.guide())
        helper = c.DOCKER_SETUP.split("<<'SCRIPT'\n")[1].split("\nSCRIPT")[0]
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "compose.yaml").touch()
            config = root / "projects"
            docker = root / "docker"
            docker.write_text("""#!/bin/bash
echo "$*" >> "$LOG"
case "$*" in
  'compose config --services') printf 'web\\npaused\\n';;
  'compose ps --status running --services') echo web;;
  'compose ps -a -q web') echo abc;;
  'compose ps -q --status running web') echo replacement;;
  'container inspect'*old|'container inspect'*abc) echo exited;;
  inspect*replacement) echo 'replacement sha256:new web 1 False running';;
  inspect*) cat <<'END'
abc sha256:old web 1 False running
old sha256:old web 1 False exited
other sha256:shared web 2 False running
third sha256:tagged web 3 False running
job sha256:old web 1 True exited
scaled sha256:old web 4 False exited
same sha256:new web 1 False exited
END
;;
  'image ls'*) printf 'sha256:old\\nsha256:shared\\nsha256:other\\n';;
  *ancestor=sha256:shared) echo container;;
  'compose up'*) exit "$FAIL";;
esac
""")
            docker.chmod(0o700)
            helper = helper.replace('/etc/pve-center-compose.list', str(config)).replace(
                'export PATH=', 'export PATH=' + tmp + ':')
            log = root / "calls"
            for mode, fail in [("", 0), ("remove-orphans ", 0), ("", 1)]:
                log.write_text("")
                config.write_text(mode + tmp + "\n")
                result = subprocess.run(["bash", "-c", helper], capture_output=True,
                                        env=dict(os.environ, LOG=str(log), FAIL=str(fail)))
                self.assertEqual(result.returncode, fail, result.stderr)
                calls = log.read_text()
                self.assertIn("compose pull web\n", calls)
                self.assertNotIn("paused", calls)
                self.assertEqual("--remove-orphans" in calls, bool(mode))
                removed = [line for line in calls.splitlines() if line.startswith("container rm")]
                self.assertEqual(removed, [] if fail else ["container rm abc", "container rm old"])
                removals = [line for line in calls.splitlines() if line.startswith("image rm")]
                self.assertEqual(removals, [] if fail else ["image rm --no-prune sha256:old"])

    def test_english_history_and_legacy_updater(self):
        from unittest.mock import patch
        c.change(self.db, dict(action="run", id="1"))
        self.assertIn("Queued", c.dashboard(self.db))
        self.db.execute("UPDATE runs SET status='Erfolgreich', output='Originalausgabe', finished=1")
        for path in ("/", "/logs/1", "/run/1"):
            page = c.page(self.db, path)
            self.assertIn("Successful", page)
            self.assertNotIn("Erfolgreich", page)
        self.assertIn("Originalausgabe", c.page(self.db, "/run/1"))
        self.assertEqual(c.page(self.db, "/anleitung"), c.page(self.db, "/guide"))
        with patch.object(c, "system_status", return_value={"message": "Eine neue Version ist verfügbar."}):
            self.assertIn("A new version is available.", c.system_page())
