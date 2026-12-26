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
    from pirate_bluetooth import app, art, bluetooth, mopidy, network, playlist, playsync, system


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
    def load(self, text, load_config=app.load_config):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "settings.ini"
            path.write_text(text, encoding="utf-8")
            return load_config(str(path))

    def test_percent_and_typing_mistakes(self):
        cfg = self.load("[bluetooth]\nname = 100% Pirate\npair_seconds = lots\nart_lookup = maybe\n"
                        "[display]\nsleep_after = 12.5\n[volume]\nstep = 7\n")
        self.assertEqual(cfg.get("bluetooth", "name"), "100% Pirate")
        self.assertEqual(cfg.getint("bluetooth", "pair_seconds"), 180)
        self.assertTrue(cfg.getboolean("bluetooth", "art_lookup"))
        self.assertEqual(cfg.getfloat("display", "sleep_after"), 12.5)
        self.assertEqual(cfg.getint("volume", "step"), 7)

    def test_the_hotspot_service_too(self):
        cfg = self.load("[wifi]\nhotspot_after_minutes = 3 min\nretry_wifi_minutes = 7.5\n", network.load_config)
        self.assertEqual(cfg.getfloat("wifi", "hotspot_after_minutes"), 3)
        self.assertEqual(cfg.getfloat("wifi", "retry_wifi_minutes"), 7.5)

    def test_saved_with_notepad(self):
        self.assertEqual(self.load("\ufeff[bluetooth]\nname = Car\n").get("bluetooth", "name"), "Car")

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


class PlayingAList(unittest.TestCase):
    """Picking a song when some of the list's songs aren't on the Pi any more: Mopidy leaves those out."""

    def play(self, uris, index, gone=()):
        r = mopidy.MopidyRemote.__new__(mopidy.MopidyRemote)
        r.rpc = mock.Mock(side_effect=lambda method, **kw: [
            {"tlid": n, "track": {"uri": u}} for n, u in enumerate(kw["uris"], 1) if u not in gone]
            if method == "core.tracklist.add" else None)
        r.play_tracks(uris, index)
        return r.rpc.call_args.kwargs["tlid"]

    def test_the_song_that_was_picked(self):
        self.assertEqual(self.play(["a", "b", "c", "d"], 2), 3)
        self.assertEqual(self.play(["a", "b", "c", "d"], 2, gone={"a"}), 3)
        self.assertEqual(self.play(["a", "b", "a", "d"], 2), 3)
        with self.assertRaisesRegex(mopidy.MopidyError, "isn't on the Pi"):
            self.play(["a", "b", "c"], 1, gone={"b"})


class LongPressInTheMenu(unittest.TestCase):
    def test_the_hotspot_isnt_music(self):
        a = app.App.__new__(app.App)
        a.pi = mock.Mock()
        a.menu_add_to_queue(app.Item("Wi-Fi hotspot", "dir", load=("network",)))
        a.pi.run.assert_not_called()
        a.menu_add_to_queue(app.Item("Song", "track", uri="local:track:x"))
        a.pi.run.assert_called_once()


class ArtWhileMopidyIsBusy(unittest.TestCase):
    def test_asked_again_next_time(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(art.threading, "Thread"):
            loader = art.ArtLoader(tmp, lambda *_a: None)
        loader._jobs = mock.Mock(**{"get.side_effect": [
            ("pi:x", mock.Mock(side_effect=mopidy.MopidyError("busy")), ()),
            ("pi:y", mock.Mock(return_value=None), ()), KeyboardInterrupt]})
        with self.assertRaises(KeyboardInterrupt):
            loader._loop()
        self.assertEqual(loader._known, {"pi:y": None})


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


class SyncWithoutMopidy(unittest.TestCase):
    """Right after power-on Mopidy can still be starting."""

    def test_no_second_copy_and_tried_again(self):
        with tempfile.TemporaryDirectory() as tmp:
            music = Path(tmp, "Music")
            music.mkdir()
            (music / "Artist - Song.mp3").touch()
            registry = playsync.Registry(os.path.join(tmp, "playlists.json"))
            registry.put({"id": "pl.x", "name": "Mix", "sync": True, "mopidy_uri": "m3u:Mix.m3u8", "saved_uris": ["old"],
                          "last_fetch": time.time(), "tracks": [{"title": "Song", "artist": "Artist", "album": "",
                                                                 "duration": None, "id": None}]})
            answers = {"core.playlists.as_list": [{"name": "Mix", "uri": "m3u:Mix.m3u8"}],
                       "core.playlists.lookup": {"uri": "m3u:Mix.m3u8"}, "core.playlists.save": {"uri": "m3u:Mix.m3u8"}}
            rpc = mock.Mock(side_effect=OSError("starting"))
            syncer = playsync.Syncer(registry, playlist.LibraryIndex(str(music), None),
                                     playlist.Picks(os.path.join(tmp, "picks.json")), rpc, str(music))
            with mock.patch.object(playlist, "store_links"):
                entry = syncer.sync("pl.x")
                self.assertIn("Mopidy", entry["error"])
                self.assertEqual(entry["saved_uris"], ["old"])
                self.assertFalse((music / "Playlists").exists())
                self.assertIn("pl.x", syncer._unsaved)
                rpc.side_effect = lambda method, **_kw: answers[method]
                entry = syncer.sync("pl.x")
            self.assertEqual((entry["error"], len(entry["saved_uris"]), syncer._unsaved), ("", 1, {}))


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


class HeadphoneVolumeTest(unittest.TestCase):
    """The phone's volume, against a stand-in for amixer that has the control's real range and steps."""

    def setUp(self):
        conf = (Path(__file__).parent.parent / "config" / "asound-pirate.conf").read_text()
        value = lambda key: float(system.re.search(rf"^\s*{key} (\S+)", conf, system.re.M).group(1))
        self.low, self.steps = value("min_dB"), value("resolution") - 1
        self.step = (value("max_dB") - self.low) / self.steps
        self.raw = None  # no control until something opens the sound card
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        patch = mock.patch.object(system, "_run", self.run_tool)
        patch.start()
        self.addCleanup(patch.stop)

    def volume(self, **kw):
        return system.HeadphoneVolume(card="x", state_file=os.path.join(self.dir.name, "volume"), **kw)

    def run_tool(self, cmd, timeout=10):
        if cmd[0] == "aplay":
            self.raw = self.raw if self.raw is not None else round(-self.low / self.step)
        elif self.raw is None:
            return mock.Mock(returncode=1, stdout="")
        elif "sset" in cmd:
            level = cmd[-1]
            self.assertIn("--", cmd)
            self.raw = 0 if level == "0%" else int((float(level[:-2]) - self.low) / self.step + 1e-6)
            self.assertTrue(0 <= self.raw <= self.steps)
        db = self.low + (self.raw or 0) * self.step
        return mock.Mock(returncode=0, stdout=f"  Front Left: {self.raw} [50%] [{db:.2f}dB]\n")

    def db(self):
        return self.low + self.raw * self.step

    def test_steps_are_exact(self):
        self.assertAlmostEqual(self.step, system.DB_STEP)
        self.assertLess(system.percent_to_db(system.MAX_VOLUME), self.low + self.step * self.steps)

    def test_as_loud_as_mopidy_at_the_same_number(self):
        v = self.volume()
        self.assertTrue(v.ensure_control())
        self.assertEqual(v.get(), 100)
        for pct, db in ((100, 0), (50, -6.02), (40, -7.96), (10, -20), (200, 6.02)):
            self.assertEqual(v.set(pct), pct)
            self.assertAlmostEqual(self.db(), db, delta=0.26)

    def test_buttons_go_all_the_way_up_and_down(self):
        v = self.volume()
        v.ensure_control()
        seen = [v.change(5) for _ in range(21)]
        self.assertEqual(seen, list(range(105, 201, 5)) + [200])
        seen = [v.change(-5) for _ in range(41)]
        self.assertEqual(seen, list(range(195, -1, -5)) + [0])
        self.assertEqual(self.raw, 0)
        self.assertEqual(v.change(5), 5)
        self.assertEqual(self.volume(maximum=100).set(150), 100)

    def test_remembered_volume_comes_back_when_the_phone_opened_the_card(self):
        self.volume_file = Path(self.dir.name, "volume")
        self.volume_file.write_text("40")
        v = self.volume()
        self.assertFalse(v.restore())
        self.run_tool(["aplay"])  # bluealsa-aplay made the control, at 100%
        v.restore_when_ready()
        self.assertEqual(v.get(), 40)
        self.assertAlmostEqual(self.db(), -7.96, delta=0.26)


class OddNamesOnTheScreen(unittest.TestCase):
    """A song title with a line break in it used to freeze the screen on the song before."""

    def test_every_screen_draws(self):
        try:
            from pirate_bluetooth.screen import Renderer
        except ImportError:
            self.skipTest("needs Pillow")
        from pirate_bluetooth.view import View
        renderer = Renderer()
        for odd in ("Song\nLive", "Song\r\n", "caf\udce9", "a\u2028b", "tab\tnul\0"):
            rows = [{"kind": "track", "label": odd}, {"kind": "dir", "label": odd, "value": odd}]
            for kind in ("idle", "playing", "connected", "pairing", "confirm", "info", "menu", "pi_idle", "handback"):
                with self.subTest(kind=kind, odd=odd):
                    frame = renderer.render(View(
                        kind=kind, title=odd, artist=odd, album=odd, phone=odd, last_phone=odd, name=odd, badge=odd,
                        info=[(odd, odd)], menu=rows, menu_total=2, menu_note=odd, overlay=("toast", odd)))
                    self.assertEqual(frame.size, (240, 240))


if __name__ == "__main__":
    unittest.main()
