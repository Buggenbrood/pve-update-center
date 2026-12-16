import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import updater as u


class UpdateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        self.old = self.base / "old"
        self.old.mkdir()
        (self.old / "REVISION").write_text("a" * 40)
        (self.base / "update.lock").touch()
        self.current = self.base / "current"
        self.current.symlink_to(self.old)
        self.latest = "b" * 40
        status = self.base / "status.json"
        self.status = lambda: json.loads(status.read_text())
        config = patch.multiple(u, BASE=self.base, CURRENT=self.current, STATUS=status)
        config.start()
        self.addCleanup(config.stop)
        api = patch.object(u, "github", side_effect=self.github)
        api.start()
        self.addCleanup(api.stop)

    def github(self, path, raw=False):
        if not raw:
            self.assertEqual(path, "commits/main")
            return json.dumps({"sha": self.latest})
        self.assertTrue(path.endswith("?ref=" + self.latest))
        return b"example"

    def test_check_changed_head(self):
        u.update("check")
        self.assertEqual(self.status()["latest"], self.latest)
        u.update("c" * 40)
        self.assertFalse(self.status()["latest"])
        self.assertEqual(self.current.resolve(), self.old)

    @patch.object(u, "restart")
    @patch.object(u.subprocess, "run")
    def test_install(self, run, restart):
        u.update(self.latest)
        self.assertEqual(run.call_args.kwargs["user"], "nobody")
        restart.assert_called_once()
        self.assertEqual((self.current / "REVISION").read_text(), self.latest)
        u.update("check")
        self.assertIn("aktuell", self.status()["message"])

    @patch.object(u, "restart", side_effect=[RuntimeError(), None])
    @patch.object(u.subprocess, "run")
    def test_rollback(self, run, restart):
        with self.assertRaisesRegex(u.UpdateError, "wiederhergestellt"):
            u.update(self.latest)
        self.assertEqual(self.current.resolve(), self.old)
        self.assertEqual(restart.call_count, 2)

    @patch.object(u.subprocess, "run")
    def test_busy(self, run):
        with (self.base / "update.lock").open() as lock:
            u.fcntl.flock(lock, u.fcntl.LOCK_SH)
            with self.assertRaisesRegex(u.UpdateError, "Später"):
                u.update(self.latest)
        self.assertEqual(self.current.resolve(), self.old)


class PublicRepositoryTest(unittest.TestCase):
    @patch.object(u.http.client, "HTTPSConnection")
    def test_public_download_ignores_old_token(self, connection):
        with tempfile.TemporaryDirectory() as tmp, patch.object(u, "CONFIG", Path(tmp)):
            (Path(tmp) / "github.token").write_text("obsolete")
            response = connection.return_value.getresponse.return_value
            response.status = 200
            response.read.return_value = b"data"
            self.assertEqual(u.github("commits/main"), b"data")
            headers = connection.return_value.request.call_args.kwargs["headers"]
            self.assertNotIn("Authorization", headers)
