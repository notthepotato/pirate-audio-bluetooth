"""The music page's server: uploads, downloads, who may do what, and power cuts.

    python3 -m unittest discover -s tests

Needs nothing but Python: a real server on this computer, a temporary music folder, no Pi and no Mopidy.
"""

import base64
import http.client
import io
import json
import os
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from pirate_bluetooth import network, playlist, playsync, settingsfile, upload  # noqa: E402

STATUS = {"wifi": {"state": "connected", "device": "wlan0"}, "usb": {}, "scan": [],
          "hotspot": {"active": False, "name": "Pirate Audio", "password": "sunkenship"}}


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name)
        self.music = self.tmp / "Music"
        self.music.mkdir()

        self.handler = upload.Handler
        for name, value in {
                "store": upload.MusicStore(str(self.music), 5 * 2**20, 0),
                "scanner": upload.LibraryScanner(None, 0),
                "nm": mock.Mock(**{"saved_wifi.return_value": [], "wifi_list.return_value": []}),
                "settings_path": str(self.tmp / "settings.ini"),
                "index": playlist.LibraryIndex(str(self.music), None),
                "registry": mock.Mock(**{"all.return_value": [], "get.return_value": None}),
                "syncer": mock.Mock(sync_hours=6),
                "password": "",
                "names": ()}.items():
            self.patch(upload.Handler, name, value)
        self.patch(upload, "NETWORK_PASSWORD_FILE", str(self.tmp / "state" / "password-set-over-network"))
        self.patch(network, "read_status", lambda: json.loads(json.dumps(STATUS)))
        self.patch(network, "request", mock.Mock())
        self.patch(upload.subprocess, "Popen", mock.Mock())
        # Everybody in these tests comes from 127.0.0.1, which counts as the Pi itself. Say where they're from instead.
        self.local = False
        self.patch(upload.Handler, "_on_local_link", lambda _h: self.local)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), upload.Handler)
        self.server.daemon_threads = True
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.port = self.server.server_address[1]
        self.password = ""

    def patch(self, *args):
        p = mock.patch.object(*args)
        p.start()
        self.addCleanup(p.stop)

    def ask(self, method, path, body=None, **headers):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        headers = {k.replace("_", "-"): v for k, v in headers.items()}
        if self.password:
            headers["Authorization"] = "Basic " + base64.b64encode(f"me:{self.password}".encode()).decode()
        if isinstance(body, dict):
            body = json.dumps(body)
        c.request(method, path, body, headers)
        r = c.getresponse()
        data = r.read()
        c.close()
        try:
            return r.status, json.loads(data)
        except ValueError:
            return r.status, data

    def put(self, path, data, **headers):
        return self.ask("PUT", "/api/upload?path=" + quote(path), data, **headers)


class Uploads(Base):
    def test_upload_and_download(self):
        song = os.urandom(300_000)
        status, reply = self.put("Artist/Album/01 Sóng.mp3", song)
        self.assertEqual((status, reply["status"]), (200, "saved"))
        self.assertEqual((self.music / "Artist" / "Album" / "01 Sóng.mp3").read_bytes(), song)
        self.assertEqual(self.put("Artist/Album/01 Sóng.mp3", song)[1]["status"], "exists")
        self.assertEqual(self.put("Artist/Album/01 Sóng.mp3", b"another")[1]["path"], "Artist/Album/01 Sóng (2).mp3")
        self.assertEqual(self.ask("GET", "/api/download?path=" + quote("Artist/Album/01 Sóng.mp3")), (200, song))
        self.assertEqual(self.ask("GET", "/api/download?path=" + quote("Artist/Album/01 Sóng.mp3"), Range="bytes=299990-"), (206, song[-10:]))
        status, data = self.ask("GET", "/api/zip?path=Artist")
        self.assertEqual(status, 200)
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            self.assertIsNone(z.testzip())
            self.assertEqual(sorted(z.namelist()), ["Artist/Album/01 Sóng (2).mp3", "Artist/Album/01 Sóng.mp3"])

    def test_nothing_outside_the_music_folder(self):
        (self.tmp / "secret.mp3").write_bytes(b"secret")
        os.symlink(self.tmp, self.music / "out")
        for path in ("../secret.mp3", "a/../../secret.mp3", "..\\secret.mp3", "/../secret.mp3", ".hidden.mp3", "a/.b/c.mp3", "", "a\0.mp3"):
            self.assertEqual(self.put(path, b"x")[0], 400, path)
            self.assertIn(self.ask("GET", "/api/download?path=" + quote(path))[0], (400, 404), path)
        self.assertEqual(self.put("out/new.mp3", b"x")[0], 400)
        self.assertEqual(self.ask("GET", "/api/download?path=out/secret.mp3")[0], 404)
        self.assertEqual((self.tmp / "secret.mp3").read_bytes(), b"secret")
        self.assertFalse((self.tmp / "new.mp3").exists())

    def test_only_music(self):
        self.assertEqual(self.put("virus.exe", b"MZ")[0], 415)
        self.assertIn("copy-protected", self.put("song.m4p", b"x")[1]["error"])
        (self.music / "notes.txt").write_text("private")
        self.assertEqual(self.ask("GET", "/api/download?path=notes.txt")[0], 404)

    def test_full_card(self):
        self.handler.store.keep_free_bytes = 2**60
        self.assertEqual(self.put("a.mp3", b"x")[0], 507)

    def test_full_card_with_the_song_on_it(self):
        (self.music / "a.mp3").write_bytes(b"12345")
        self.handler.store.keep_free_bytes = 2**60
        self.assertEqual(self.ask("GET", "/api/check?path=a.mp3&size=5")[1], {"ok": True, "exists": True})
        self.assertEqual(self.ask("GET", "/api/check?path=b.mp3&size=5")[1]["status"], 507)

    def test_the_same_song_again(self):
        for body in (b"one", b"other", b"other", b"one"):
            self.assertEqual(self.put("a.mp3", body)[0], 200)
        self.assertEqual(sorted(p.name for p in self.music.iterdir()), ["a (2).mp3", "a.mp3"])

    def test_names_uploads_dont_make(self):
        """Copied from a Mac over SSH (an e and an accent), or from an old zip (not UTF-8 at all)."""
        (self.music / "Beyonce\u0301").mkdir()
        (self.music / "Beyonce\u0301" / "De\u0301ja\u0300 Vu.mp3").write_bytes(b"song")
        with open(os.path.join(os.fsencode(self.music), b"caf\xe9.mp3"), "wb") as fh:
            fh.write(b"old")
        folder = self.ask("GET", "/api/browse?path=")[1]["folders"][0]["name"]
        song = self.ask("GET", "/api/browse?path=" + quote(folder))[1]["files"][0]["name"]
        self.assertEqual(self.ask("GET", "/api/download?path=" + quote(f"{folder}/{song}"))[1], b"song")
        status, data = self.ask("GET", "/api/zip?path=")
        self.assertEqual((status, len(zipfile.ZipFile(io.BytesIO(data)).namelist())), (200, 2))
        self.assertEqual(len(self.handler.index.entries()), 2)
        self.assertEqual(self.ask("GET", "/api/download?path=" + quote("x/../../secret.mp3"))[0], 400)

    def test_cut_off_upload_leaves_nothing(self):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.putrequest("PUT", "/api/upload?path=half.mp3")
        c.putheader("Content-Length", "100000")
        c.endheaders()
        c.send(b"x" * 50000)
        c.sock.shutdown(1)
        c.getresponse().read()
        c.close()
        self.assertEqual(list(self.music.iterdir()), [])

    def test_leftovers_of_a_power_cut_are_removed(self):
        album = self.music / "Artist" / "Album"
        album.mkdir(parents=True)
        for name in (".song.mp3.uploading-812-1401", ".Me - Tune.wav.part"):
            (album / name).write_bytes(b"half")
        for name in ("song.mp3", "uploading-1-2.mp3", ".nomedia"):
            (album / name).write_bytes(b"keep")
        self.assertEqual(self.handler.store.remove_unfinished(), 2)
        self.assertEqual(sorted(p.name for p in album.iterdir()), [".nomedia", "song.mp3", "uploading-1-2.mp3"])

    def test_on_the_card_before_it_gets_its_name(self):
        order = []
        fsync, replace = os.fsync, os.replace
        with mock.patch.object(upload.os, "fsync", lambda fd: (order.append("fsync"), fsync(fd))), \
                mock.patch.object(upload.os, "replace", lambda a, b: (order.append("rename"), replace(a, b))):
            self.put("a.mp3", b"x" * 1000)
        self.assertEqual(order[:2], ["fsync", "rename"])


class WhoMayDoWhat(Base):
    def test_other_web_sites(self):
        host = f"raspberrypi.local:{self.port}"
        self.assertEqual(self.put("a.mp3", b"x", Host=host, Origin=f"http://{host}")[0], 200)
        self.assertEqual(self.put("b.mp3", b"x", Host=host, Origin="http://evil.example")[0], 403)
        self.assertEqual(self.ask("POST", "/api/settings", {"changes": {}}, Host=host, Origin="https://evil.example")[0], 403)
        # A web site that points its own name at the Pi's address: the same "site" for the browser
        evil = f"evil.example:{self.port}"
        self.assertEqual(self.put("c.mp3", b"x", Host=evil, Origin=f"http://{evil}")[0], 403)
        self.handler.names = ("evil.example",)      # ... unless it's really yours
        self.assertEqual(self.put("c.mp3", b"x", Host=evil, Origin=f"http://{evil}")[0], 200)
        for own in ("192.168.1.20", "10.42.0.1:6681", "[fe80::1]:6681", "raspberrypi", "Pi.lan:6681", "localhost:6681"):
            self.assertEqual(self.put("d.mp3", b"x", Host=own, Origin=f"http://{own}")[0], 200, own)

    def test_password(self):
        self.handler.password = "open sesame"
        self.assertEqual(self.ask("GET", "/api/status")[0], 401)
        self.assertEqual(self.put("a.mp3", b"x")[0], 401)
        self.password = "wrong"
        self.assertEqual(self.ask("GET", "/")[0], 401)
        self.password = "open sesame"
        self.assertEqual(self.ask("GET", "/api/status")[0], 200)

    def may_change_wifi(self):
        info = self.ask("GET", "/api/network")[1]
        status = self.ask("POST", "/api/network/hotspot", {"on": True})[0]
        self.assertEqual(status, 200 if info["can_change"] else 403)
        self.assertEqual("password" in info["status"]["hotspot"], info["can_change"])   # the hotspot's password
        self.assertNotIn(self.ask("POST", "/api/settings", {"changes": {"wifi.hotspot_name": "Boat"}})[0], (500,))
        return info["can_change"]

    def set_password(self, new):
        status, reply = self.ask("POST", "/api/settings", {"changes": {"upload.password": new}})
        self.assertEqual(status, 200, reply)
        self.password = new

    def test_strangers_cant_change_the_wifi(self):
        self.assertFalse(self.may_change_wifi())
        self.set_password("stranger")                   # give the page a password, then use it...
        self.assertFalse(self.may_change_wifi())        # ... doesn't get them in
        self.handler.password = settingsfile.read(self.handler.settings_path)["upload.password"]
        self.assertEqual(self.handler.password, "stranger")   # (nor after a restart)
        self.assertFalse(self.may_change_wifi())
        self.set_password("another")
        self.assertFalse(self.may_change_wifi())

    def test_the_owner_can(self):
        self.local = True                               # through the hotspot or the USB cable
        self.assertTrue(self.may_change_wifi())
        self.set_password("mine")
        self.local = False                              # from now on from anywhere, with that password
        self.assertTrue(self.may_change_wifi())
        self.set_password("mine too")                   # and the next one is as good
        self.assertTrue(self.may_change_wifi())

    def test_password_from_settings_ini(self):
        self.set_password("stranger")
        self.handler.password = self.password = "typed over SSH"
        self.assertTrue(self.may_change_wifi())


class Settings(unittest.TestCase):
    def test_keeps_comments_and_reads_back(self):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "settings.ini")
            text = (Path(__file__).parent.parent / "config" / "settings.ini").read_text()
            Path(path).write_text(text)
            changes = settingsfile.validate({"upload.password": "a%b #c", "volume.step": 7, "display.sleep_after": "0",
                                             "wifi.hotspot_password": "correct horse"})
            self.assertEqual(settingsfile.write(changes, path), {"pirate-bluetooth", "pirate-network"})
            now = settingsfile.read(path)
            self.assertEqual((now["upload.password"], now["volume.step"], now["wifi.hotspot_password"]), ("a%b #c", "7", "correct horse"))
            comments = [ln for ln in text.splitlines() if ln.startswith("#")]
            self.assertEqual([ln for ln in Path(path).read_text().splitlines() if ln.startswith("#")], comments)
            self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        for bad in ({"volume.step": 99}, {"volume.step": "x"}, {"nope.nope": 1}, {"wifi.hotspot_password": "short"},
                    {"bluetooth.name": "a\n[upload]\nport = 1"}):
            with self.assertRaises(settingsfile.SettingsError):
                settingsfile.validate(bad)
        self.assertTrue(playsync)


if __name__ == "__main__":
    unittest.main()
