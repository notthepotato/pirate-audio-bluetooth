"""The screen program, the hotspot service and the playlist sync, without a Pi, Bluetooth or Mopidy.

    python3 -m unittest discover -s tests
"""

import http.client
import os
import sys
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


class FakeGLib(types.ModuleType):
    """Just enough of GLib to import the modules and run their callbacks right away."""
    Error = type("Error", (Exception,), {})

    def idle_add(self, fn, *args):
        fn(*args)
        return 1

    def timeout_add(self, *_args):
        return 1

    timeout_add_seconds = timeout_add

    def source_remove(self, _source):
        return True


glib = FakeGLib("gi.repository.GLib")
repository = types.ModuleType("gi.repository")
repository.GLib, repository.Gio = glib, mock.MagicMock()
gi = types.ModuleType("gi")
gi.repository = repository
with mock.patch.dict(sys.modules, {"gi": gi, "gi.repository": repository}):
    from pirate_bluetooth import app, art, bluetooth, mopidy, network, playlist, playsync


class Switching(unittest.TestCase):
    """The phone starts playing while the Pi's music plays."""

    def setUp(self):
        a = self.app = app.App.__new__(app.App)
        a.source, a.last_used, a.pi_state = "pi", "mopidy", {"available": True, "state": "playing"}
        a._pi_stops, a._pi_stopped_at = 0, 0.0
        a.phone, a.has_player, a.np = "iPhone", True, mock.Mock(playing=True)
        a.mopidy = mock.Mock(restoring=False)
        a.volume, a.bt, a.art = mock.Mock(card=None), mock.Mock(), mock.Mock()
        a.menu = mock.Mock(open=False)
        a.pi_track_uri, a.pi_art_key, a.last_activity = None, None, 0.0
        a._last_used_file = "/nonexistent/last-used.json"
        self.jobs = []
        a.pi = mock.Mock()
        a.pi.run = lambda fn, *args, on_done=None, on_error=None: self.jobs.append((fn, on_done))
        for name in ("wake", "request_render", "toast"):
            setattr(a, name, mock.Mock())
        self.addCleanup(mock.patch.stopall)
        mock.patch.object(app, "write_json").start()

    def playing(self, read_at):
        self.app.on_pi_state({"available": True, "state": "playing", "track": None, "read_at": read_at})

    def test_late_news_doesnt_take_the_sound_back_from_the_phone(self):
        before = time.monotonic()
        self.app.switch_to("bluetooth", play=False)
        self.playing(before)                      # read before the Stop, delivered after the switch
        self.assertEqual(self.app.source, "bluetooth")
        self.jobs[0][1]("playing")                # the Stop is done
        self.playing(before)                      # an even slower answer from before it
        self.assertEqual(self.app.source, "bluetooth")
        self.app.bt.command.assert_not_called()   # the phone wasn't paused

    def test_iris_can_still_take_over(self):
        self.app.switch_to("bluetooth", play=False)
        self.jobs[0][1]("playing")
        self.playing(time.monotonic() + 0.01)     # somebody pressed play in Iris
        self.assertEqual(self.app.source, "pi")
        self.app.bt.command.assert_called_once_with("pause")


class Settings(unittest.TestCase):
    def load(self, text):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.ini"
            path.write_text(text, encoding="utf-8")
            return app.load_config(str(path))

    def test_percent_and_typing_mistakes(self):
        cfg = self.load("[bluetooth]\nname = 100% Pirate\npair_seconds = lots\nart_lookup = maybe\n"
                        "[display]\nsleep_after = 12.5\n[volume]\nstep = 7\n")
        self.assertEqual(cfg.get("bluetooth", "name"), "100% Pirate")
        self.assertEqual(cfg.getint("bluetooth", "pair_seconds"), 180)
        self.assertTrue(cfg.getboolean("bluetooth", "art_lookup"))
        self.assertEqual(cfg.getfloat("display", "sleep_after"), 12.5)
        self.assertEqual(cfg.getint("volume", "step"), 7)

    def test_broken_file(self):
        self.assertEqual(self.load("nonsense\n[bluetooth\n").get("bluetooth", "name"), "Pirate Audio")


class MopidyAnswers(unittest.TestCase):
    def test_cut_short(self):
        remote = mopidy.MopidyRemote.__new__(mopidy.MopidyRemote)
        remote.rpc_url = "http://127.0.0.1:1/mopidy/rpc"
        remote._opener = mock.MagicMock()
        remote._opener.open.return_value.__enter__.return_value.read.side_effect = http.client.IncompleteRead(b"{")
        with self.assertRaises(mopidy.MopidyError):
            remote.rpc("core.get_version")


class PairingCode(unittest.TestCase):
    def client(self):
        c = bluetooth.BluetoothClient.__new__(bluetooth.BluetoothClient)
        c._on_agent, c._on_update = mock.Mock(), mock.Mock()
        c.objects, c._last, c.device_path, c.present, c._started = {}, {}, None, True, True
        c.reconnect_until, c.pairing, c._pairing_source = 0.0, True, 5
        c._pending = (mock.Mock(), "/dev", 1)
        return c

    def test_a_code_on_screen_outlives_pairing_mode(self):
        c = self.client()
        c._pairing_timeout()
        self.assertTrue(c.pairing and c._pending)
        c.answer(True)
        c._pairing_timeout()
        self.assertFalse(c.pairing)
        c._on_agent.assert_not_called()

    def test_the_code_leaves_the_screen_when_it_no_longer_counts(self):
        c = self.client()
        c.stop_pairing()
        c._on_agent.assert_called_once_with("cancel", "", "")


class Requests(unittest.TestCase):
    """The hotspot service, on a Pi whose clock starts up behind."""

    def test_join_after_the_clock_went_back(self):
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch.object(network, "STATE_DIR", tmp), \
                mock.patch.object(network, "REQUEST_FILE", os.path.join(tmp, "request.json")), \
                mock.patch.object(network, "PASSWORD_FILE", os.path.join(tmp, "password")), \
                mock.patch.object(network, "STATUS_FILE", os.path.join(tmp, "network.json")):
            now = [2_000_000.0]
            with mock.patch.object(network.time, "time", lambda: now[0]):
                network.request(join="old", hotspot=False)
                now[0] -= 3000    # power cut, no Wi-Fi: the clock is where it was last saved
                nm = mock.Mock(**{"wifi_device.return_value": {"device": "wlan0", "state": "disconnected",
                                                               "connection": ""},
                                  "saved_wifi.return_value": [], "wifi_list.return_value": []})
                w = network.Watcher(network.load_config("/nonexistent"), nm=nm, clock=lambda: now[0],
                                    sleep=lambda _s: None)
                w.step()
                nm.up.assert_not_called()     # yesterday's request stays done
                network.request(join="new-uuid")
                w.step()
                nm.up.assert_called_once_with("new-uuid", wait=45)
                w.step()
                nm.up.assert_called_once()    # and only once


class OtherAlphabets(unittest.TestCase):
    def entry(self, artist, title):
        rel = f"{artist}/{title}.mp3"
        return {"rel": rel, "path": "/m/" + rel, "title": title, "artist": artist, "album": "", "length": None,
                "tagged": True, "local_uri": "local:track:" + rel, "uri": "local:track:" + rel}

    def test_playlist_matching(self):
        songs = [("宇多田ヒカル", "初恋"), ("Кино", "Группа крови"), ("아이유", "밤편지"), ("Björk", "Jóga")]
        entries = [self.entry(a, t) for a, t in songs]
        wanted = [{"title": t, "artist": a, "album": "", "duration": None, "id": None} for a, t in songs]
        wanted.append({"title": "ガラス", "artist": "宇多田ヒカル", "album": "", "duration": None, "id": None})
        rows = playlist.match(wanted, entries)
        self.assertEqual([r["status"] for r in rows], ["on_pi"] * 4 + ["missing"])
        self.assertEqual([r["match"]["title"] for r in rows[:4]], [t for _a, t in songs])
        self.assertEqual(len({playlist.track_key(t) for t in wanted}), 5)
        self.assertEqual(playlist.split_title("Beyoncé (Live) [feat. X]"), ("beyonce", {"live"}))

    def test_every_album_has_its_own_art(self):
        with tempfile.TemporaryDirectory() as tmp:
            loader = art.ArtLoader(tmp, mock.Mock(), lookup_online=False)
            albums = [("宇多田ヒカル", "初恋"), ("宇多田ヒカル", "Fantôme"), ("Кино", "Группа крови"), ("아이유", "Palette"),
                      ("Justice", "✝"), ("Ed Sheeran", "÷"), ("Ed Sheeran", "×"), ("かな", "か"), ("かな", "が")]
            self.assertEqual(len({loader.for_phone(a, b, "") for a, b in albums}), len(albums))
            self.assertEqual(loader.for_phone("Beyoncé", "Lemonade (Deluxe)", ""),
                             loader.for_phone("Beyonce", "Lemonade", ""))


class SyncWithoutInternet(unittest.TestCase):
    def test_backs_off(self):
        clock = [1000.0]
        entry = {"id": "pl.abc", "name": "x", "sync": True, "last_fetch": 0, "tracks": [], "missing": []}
        registry = mock.Mock(**{"get.return_value": entry, "update.side_effect": lambda _id, **c: entry.update(c) or entry})
        index = mock.Mock(**{"entries.return_value": []})
        syncer = playsync.Syncer(registry, index, mock.Mock(**{"load.return_value": {}}), None, "/m")
        with mock.patch.object(playsync.time, "monotonic", lambda: clock[0]), \
                mock.patch.object(playsync.pl, "fetch_page", side_effect=playlist.PlaylistError("offline")) as fetch:
            for _minute in range(24 * 60):
                clock[0] += 60
                if syncer._due(entry):
                    syncer.sync("pl.abc", refetch=True)
            self.assertLessEqual(fetch.call_count, 9)
            self.assertGreaterEqual(fetch.call_count, 5)
            fetch.side_effect = None
            page = {"tracks": [{"title": "a", "artist": "b", "album": "", "duration": None, "id": "1"}],
                    "reported": 1, "name": "x", "artwork": ""}
            with mock.patch.object(playsync.pl, "parse_page", return_value=page), \
                    mock.patch.object(playsync.pl, "store_links"):
                syncer.sync("pl.abc", refetch=True, force=True)    # "Sync now" doesn't wait
            self.assertEqual(syncer._failed, {})
            self.assertFalse(syncer._due(entry))


if __name__ == "__main__":
    unittest.main()
