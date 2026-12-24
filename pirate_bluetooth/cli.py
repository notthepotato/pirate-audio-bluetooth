"""pirate-bluetooth: status, pairing and housekeeping from the command line (e.g. over SSH).

Talks to BlueZ directly over D-Bus instead of using bluetoothctl, because bluetoothctl registers
its own pairing agent, which would take the code-confirmation step away from the Pirate Audio screen.
"""

import argparse
import configparser
import getpass
import os
import re
import shutil
import socket
import subprocess
import sys
import time

from gi.repository import Gio, GLib

from . import mopidyconf, network
from .system import restart_mopidy_keeping_queue
from .upload import _mopidy_execstart, mopidy_config_files, mopidy_library_enabled

BLUEZ = "org.bluez"
ADAPTER = "org.bluez.Adapter1"
DEVICE = "org.bluez.Device1"
SETTINGS = os.path.expanduser("~/.config/pirate-bluetooth/settings.ini")
# Read by the pirate-bluealsa-aplay service. PIRATE_TEST_ROOT is only set by the test suite.
LATENCY_FILE = os.environ.get("PIRATE_TEST_ROOT", "") + "/etc/default/pirate-bluetooth-latency"
APLAY_UNIT = "pirate-bluealsa-aplay"
# bluealsa-aplay's playback buffer (microseconds): it starts playing once the buffer is full, so this is
# the delay the Pi adds. Keep in step with latency_opts() in install.sh.
LATENCY_LEVELS = {  # buffer µs, period µs, delay on the Pi, note
    "low": (100000, 20000, "about 0.1 s on the Pi", "snappiest; may crackle while Wi-Fi is busy"),
    "normal": (200000, 40000, "about 0.2 s on the Pi", "the default"),
    "safe": (500000, 100000, "about 0.5 s on the Pi", "BlueALSA's own default; most robust"),
}


class Bluez:
    def __init__(self, bus="system"):
        self.conn = Gio.bus_get_sync(Gio.BusType.SESSION if bus == "session" else Gio.BusType.SYSTEM)
        reply = self.conn.call_sync(BLUEZ, "/", "org.freedesktop.DBus.ObjectManager",
                                    "GetManagedObjects", None, None, Gio.DBusCallFlags.NONE, 5000, None)
        self.objects = reply.unpack()[0]
        adapters = sorted(p for p, i in self.objects.items() if ADAPTER in i)
        if not adapters:
            sys.exit("No Bluetooth adapter found. Is Bluetooth turned on? (sudo rfkill unblock bluetooth)")
        self.adapter = adapters[0]

    def adapter_props(self):
        return self.objects[self.adapter][ADAPTER]

    def devices(self, paired_only=True):
        out = []
        for path, ifaces in sorted(self.objects.items()):
            dev = ifaces.get(DEVICE)
            if dev and (dev.get("Paired") or not paired_only):
                out.append((path, dev))
        return out

    def set(self, path, iface, prop, variant):
        self.conn.call_sync(BLUEZ, path, "org.freedesktop.DBus.Properties", "Set",
                            GLib.Variant("(ssv)", (iface, prop, variant)), None,
                            Gio.DBusCallFlags.NONE, 5000, None)

    def call(self, path, iface, method, args=None):
        self.conn.call_sync(BLUEZ, path, iface, method, args, None, Gio.DBusCallFlags.NONE, 10000, None)


def upload_port():
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(SETTINGS)
    return cfg.getint("upload", "port", fallback=6681)


def phone_art_status():
    """How the phone's album art gets to the screen, in a few words."""
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(SETTINGS)
    online = cfg.getboolean("bluetooth", "art_lookup", fallback=True)
    over_bt = cfg.getboolean("bluetooth", "phone_art", fallback=True)
    fallback = "looked up online" if online else "none (art_lookup = no)"
    if not over_bt:
        return f"{fallback} (phone_art = no)"
    try:
        res = subprocess.run(["dpkg-query", "-W", "-f=${Version}", "bluez"], capture_output=True, text=True)
        version = res.stdout.strip()
    except OSError:
        version = ""
    m = re.match(r"(\d+)\.(\d+)", version)
    if not m or (int(m.group(1)), int(m.group(2))) < (5, 79):
        why = f"BlueZ {m.group(0)} is too old to get it from the phone" if m else "BlueZ version unknown"
        return f"{fallback} ({why}; Trixie can)"
    main = configparser.ConfigParser(strict=False, interpolation=None)
    try:
        main.read("/etc/bluetooth/main.conf")
    except configparser.Error:
        pass
    if main.get("General", "Experimental", fallback="false").strip().lower() != "true":
        return f"{fallback} (to get it from the phone: sudo ./install.sh switches on BlueZ's Experimental)"
    if not os.path.exists("/usr/share/dbus-1/services/org.bluez.obex.service"):
        return f"{fallback} (to get it from the phone: sudo apt install bluez-obexd)"
    return f"sent by the phone over Bluetooth when it offers it, else {fallback}"


def current_latency():
    try:
        with open(LATENCY_FILE, encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("PIRATE_LATENCY="):
                    level = line.split("=", 1)[1].strip()
                    if level in LATENCY_LEVELS:
                        return level
    except OSError:
        pass
    return "safe"  # no setting: bluealsa-aplay uses its built-in 0.5 s buffer


def cmd_latency(args):
    if not args.level:
        now = current_latency()
        print(f"Bluetooth delay: {now} ({LATENCY_LEVELS[now][2]})")
        print()
        print("Change it with:  pirate-bluetooth latency low|normal|safe")
        for level, (_b, _p, delay, note) in LATENCY_LEVELS.items():
            print(f"  {level:<7} {delay}: {note}")
        print("Your phone and the Bluetooth link add roughly another 0.1-0.2 s that the Pi can't change.")
        return
    buffer_us, period_us, delay, _note = LATENCY_LEVELS[args.level]
    content = ("# Written by the Pirate Audio Bluetooth add-on. Change with: pirate-bluetooth latency low|normal|safe\n"
               f"PIRATE_LATENCY={args.level}\n"
               f'PIRATE_LATENCY_OPTS="--pcm-buffer-time={buffer_us} --pcm-period-time={period_us}"\n')
    print("Changing the Bluetooth audio delay needs your password (sudo).")
    res = subprocess.run(["sudo", "tee", LATENCY_FILE], input=content, text=True, stdout=subprocess.DEVNULL)
    if res.returncode != 0:
        sys.exit(f"Couldn't write {LATENCY_FILE}")
    res = subprocess.run(["sudo", "systemctl", "restart", APLAY_UNIT])
    if res.returncode != 0:
        sys.exit(f"Saved, but restarting {APLAY_UNIT} failed. Try: sudo systemctl restart {APLAY_UNIT}")
    print(f"Bluetooth delay is now {args.level} ({delay}).")
    if args.level == "low":
        print("If you hear crackles or dropouts, go back with:  pirate-bluetooth latency normal")


# == logs ==================================================================================
# Raspberry Pi OS keeps its journal in memory, where "journalctl --user -u ..." finds nothing; the user
# services' lines are in the system journal instead, under _SYSTEMD_USER_UNIT.
LOG_PARTS = {
    "screen": [("_SYSTEMD_USER_UNIT", "pirate-bluetooth.service")],
    "upload": [("_SYSTEMD_USER_UNIT", "pirate-upload.service")],
    "audio": [("_SYSTEMD_UNIT", "pirate-bluealsa.service"), ("_SYSTEMD_UNIT", "pirate-bluealsa-aplay.service")],
    "mopidy": [("_SYSTEMD_USER_UNIT", "mopidy.service")],
    "network": [("_SYSTEMD_USER_UNIT", "pirate-network.service")],
}


def cmd_logs(args):
    parts = [args.part] if args.part else ["screen", "upload", "audio", "network"]
    matches = []
    for part in parts:
        for field, unit in LOG_PARTS[part]:
            matches += (["+"] if matches else []) + [f"{field}={unit}"]
    cmd = ["journalctl", "--no-pager", *(["-f"] if args.follow else ["-n", str(args.lines)]), *matches]
    if os.geteuid() != 0:
        cmd.insert(0, "sudo")  # reading the system journal needs it unless you're in the adm group
    os.execvp(cmd[0], cmd)


# == Mopidy's music library (Mopidy-Local) ===================================================
def switch_on_local(path):
    """Put 'enabled = true' in the [local] section of one Mopidy config file (backed up first)."""
    return mopidyconf.set_option(path, "local", "enabled", "true", backup_suffix=".before-library-on")


def cmd_library(args):
    argv = _mopidy_execstart()
    if not argv:
        sys.exit("Mopidy isn't set up as a user service on this Pi.")
    files = mopidy_config_files(argv)
    state = mopidy_library_enabled(files)
    if not args.action:
        print(f"Mopidy's music library (Mopidy-Local): {({True: 'on', False: 'off'}).get(state, 'unknown')}")
        if state is False:
            print("Songs only show in Iris under Browse > Files. Switch the library on with:  pirate-bluetooth library on")
        return

    if state:
        print("Mopidy-Local is already switched on in Mopidy's settings.")
    else:
        target = files[-1]  # Mopidy reads its files in order, so the last one has the final say
        backup = switch_on_local(target)
        print(f"Switched Mopidy-Local on in {target} (your old file: {backup})")

    running = subprocess.run(["systemctl", "--user", "is-active", "mopidy"], capture_output=True,
                             text=True).stdout.strip() == "active"
    if running:
        cfg = configparser.ConfigParser(interpolation=None)
        cfg.read(SETTINGS)
        print("Restarting Mopidy (its queue is put back afterwards)…")
        restart_mopidy_keeping_queue(cfg.get("mopidy", "rpc_url", fallback="http://127.0.0.1:6680/mopidy/rpc"))
    else:
        print("Mopidy isn't running right now (Bluetooth may have it paused); the change applies when it starts.")

    print("Adding your music to the library (big collections take a while)…")
    res = subprocess.run(["nice", "-n", "10", *argv, "local", "scan"], capture_output=True, text=True)
    output = f"{res.stdout}\n{res.stderr}"
    if "disabled extension local" in output:
        reasons = [l.strip() for l in output.splitlines() if "Disabled extension local" in l
                   or "configuration errors" in l or l.strip().startswith("local/")]
        print("Mopidy still keeps Mopidy-Local switched off" + (": " + " ".join(reasons) if reasons else
              ". Run 'pirate-bluetooth logs mopidy' to see why."))
        sys.exit(1)
    for line in output.splitlines():
        if any(word in line for word in ("Failed scanning", "Done scanning", "Scanned", "Found")):
            print("  " + line.strip())
    print("Done. In Iris, your songs are under Browse > Local media (WAVs without tags are listed by file name)."
          if res.returncode == 0 else f"The library scan didn't finish (exit code {res.returncode}).")


def name_of(dev):
    return dev.get("Alias") or dev.get("Name") or dev.get("Address", "?")


def cmd_status(bz, _args):
    a = bz.adapter_props()
    print(f"Bluetooth name:  {a.get('Alias', '?')}")
    print(f"Powered:         {'yes' if a.get('Powered') else 'no'}")
    print(f"Pairing mode:    {'on' if a.get('Discoverable') else 'off'}")
    paired = bz.devices()
    if not paired:
        print("Paired phones:   none (run: pirate-bluetooth pair)")
    for i, (_path, dev) in enumerate(paired):
        label = "Paired phones:  " if i == 0 else "                "
        state = "connected" if dev.get("Connected") else "not connected"
        print(f"{label} {name_of(dev)} ({state})")
    level = current_latency()
    print(f"{'Bluetooth delay:':<17}{level} ({LATENCY_LEVELS[level][2]})")
    print(f"{'Phone album art:':<17}{phone_art_status()}")
    argv = _mopidy_execstart()
    if argv:
        files = mopidy_config_files(argv)
        own = mopidyconf.runs_own_screen(argv, files)
        print(f"{'Screen, buttons:':<17}" + ("Mopidy's own; the add-on borrows them while the phone plays" if own
                                             else "the add-on, for the phone and the Pi's music (hold A: menu)"))
        library = mopidy_library_enabled(files)
        if library is False:
            print(f"{'Music library:':<17}off (pirate-bluetooth library on)")
    for unit in ("pirate-bluealsa", "pirate-bluealsa-aplay"):
        res = subprocess.run(["systemctl", "is-active", unit], capture_output=True, text=True)
        print(f"{unit + ':':<23}{res.stdout.strip() or 'unknown'}")
    res = subprocess.run(["systemctl", "--user", "is-active", "pirate-upload"], capture_output=True, text=True)
    state = res.stdout.strip() or "unknown"
    port = upload_port()
    where = f" - http://{socket.gethostname()}.local:{port}" if state == "active" else ""
    print(f"{'Music page:':<23}{state}{where}")
    for label, value in network_lines():
        print(f"{label + ':':<23}{value}")


# == Wi-Fi, the hotspot and the USB cable ===========================================================
def network_lines():
    """What `pirate-bluetooth status` says about how to reach the Pi."""
    st = network.read_status()
    if not st:
        active = _run(["systemctl", "--user", "is-active", "pirate-network"])[1] or "not installed"
        return [("Wi-Fi hotspot", f"the network part isn't running ({active}); see: pirate-bluetooth logs network")]
    wifi, hs, usb = st.get("wifi") or {}, st.get("hotspot") or {}, st.get("usb") or {}
    out = []
    if wifi.get("state") == "connected" and wifi.get("ssid"):
        out.append(("Wi-Fi", f"{wifi['ssid']} ({wifi.get('ip', '')})"))
    elif wifi.get("state") != "hotspot":
        out.append(("Wi-Fi", "not connected"))
    if hs.get("active"):
        out.append(("Wi-Fi hotspot", f"ON: \"{hs.get('name')}\", password {hs.get('password')}, the Pi is {hs.get('ip')}"
                    + (f" ({hs['clients']} connected)" if hs.get("clients") else "")))
    else:
        after = max(1, round(hs.get("after", 180) / 60))
        out.append(("Wi-Fi hotspot", f"off (comes on by itself after {after} min without Wi-Fi)" if hs.get("auto")
                    else "off (only from the menu or: pirate-bluetooth hotspot on)"))
    if hs.get("error"):
        out.append(("Hotspot problem", hs["error"]))
    if usb.get("enabled"):
        out.append(("USB cable", f"connected ({usb.get('ip') or network.USB_SHARED_IP})" if usb.get("connected")
                    else f"ready: plug a computer into {usb.get('port')}"))
    return out


def _wait_for(test, seconds):
    end = time.time() + seconds
    while time.time() < end:
        st = network.read_status() or {}
        if test(st):
            return st
        time.sleep(1)
    return None


def cmd_hotspot(args):
    st = network.read_status()
    if args.action and not st:
        sys.exit("The add-on's network part isn't running (systemctl --user status pirate-network).")
    if args.action == "on":
        wifi = (st.get("wifi") or {})
        if wifi.get("state") == "connected" and os.environ.get("SSH_CONNECTION") and sys.stdin.isatty():
            answer = input(f"This takes the Pi off {wifi.get('ssid')}, which ends this SSH session. Go ahead? [y/N] ")
            if not answer.lower().startswith("y"):
                return
        network.request(hotspot=True)
        print("Switching the hotspot on…")
        st = _wait_for(lambda s: (s.get("hotspot") or {}).get("active") or (s.get("hotspot") or {}).get("error"), 45) or st
    elif args.action == "off":
        network.request(hotspot=False)
        print("Hotspot off: the Pi looks for your Wi-Fi.")
        st = _wait_for(lambda s: not (s.get("hotspot") or {}).get("active"), 20) or st
    elif args.action in ("auto-on", "auto-off"):
        network.request(auto=args.action == "auto-on")
        st = _wait_for(lambda s: (s.get("hotspot") or {}).get("auto") == (args.action == "auto-on"), 10) or st
    if not st:
        sys.exit("The add-on's network part isn't running (systemctl --user status pirate-network).")
    hs = st.get("hotspot") or {}
    for label, value in network_lines():
        print(f"{label + ':':<17}{value}")
    if not hs.get("active"):
        print(f"{'Name, password:':<17}\"{hs.get('name')}\", {hs.get('password')} (settings.ini [wifi] changes them)")
    print()
    port = upload_port()
    print(f"While it's on: join the Wi-Fi \"{hs.get('name')}\" on your phone or computer, then open")
    print(f"http://{hs.get('ip', network.HOTSPOT_IP)}:{port} (the music page, where you can add a Wi-Fi) or: "
          f"ssh {getpass.getuser()}@{hs.get('ip', network.HOTSPOT_IP)}")
    print("Change it:  pirate-bluetooth hotspot on|off|auto-on|auto-off")


def cmd_wifi(args):
    nm = network.Nm()
    try:
        if args.action == "add":
            if not args.name:
                sys.exit('Which Wi-Fi? pirate-bluetooth wifi add "Name" [password]')
            password = args.password if args.password is not None else getpass.getpass(
                f"Password for {args.name} (empty for an open network): ")
            if password and not 8 <= len(password) <= 63:
                sys.exit("Wi-Fi passwords are 8 to 63 characters.")
            seen = {w["ssid"]: w for w in nm.wifi_list()}
            uuid = nm.add_wifi(args.name, password, device=(nm.wifi_device() or {}).get("device", ""),
                               security=seen.get(args.name, {}).get("security", ""), hidden=args.name not in seen)
            print(f"Saved {args.name}. The Pi joins it by itself when it's in range"
                  + (" (it isn't right now)." if args.name not in seen else "."))
            if args.join:
                network.request(join=uuid)
                print("Switching to it now…")
            return
        saved = nm.saved_wifi()
        if args.action in ("forget", "join"):
            match = [w for w in saved if args.name in (w["ssid"], w["name"])]
            if not match:
                sys.exit(f"No saved Wi-Fi called {args.name!r}. Saved: " + (", ".join(w["ssid"] for w in saved) or "none"))
            if args.action == "forget":
                nm.forget(match[0]["uuid"])
                print(f"Forgot {match[0]['ssid']}.")
            else:
                network.request(join=match[0]["uuid"])
                print(f"Switching to {match[0]['ssid']}… (if this is an SSH session over Wi-Fi, it ends now)")
            return
        st = network.read_status() or {}
        current = (st.get("wifi") or {}).get("ssid")
        print("Saved Wi-Fi networks (the Pi joins whichever is in range):")
        for w in saved:
            print(f"  {'*' if w['ssid'] == current else ' '} {w['ssid']}" + ("" if w["autoconnect"] else "  (not automatic)"))
        if not saved:
            print("  none")
        try:
            around = nm.wifi_list()
        except network.NmError:
            around = []
        if around:
            print("In range now: " + ", ".join(f"{w['ssid']} ({w['signal']}%)" for w in around[:12]))
        print('Add one:  pirate-bluetooth wifi add "Name"   (forget/join "Name" too)')
    except network.NmError as err:
        sys.exit(f"Wi-Fi: {err}")


def cmd_pair(bz, args):
    seconds = GLib.Variant("u", args.seconds)
    bz.set(bz.adapter, ADAPTER, "PairableTimeout", seconds)
    bz.set(bz.adapter, ADAPTER, "DiscoverableTimeout", seconds)
    bz.set(bz.adapter, ADAPTER, "Pairable", GLib.Variant("b", True))
    bz.set(bz.adapter, ADAPTER, "Discoverable", GLib.Variant("b", True))
    name = bz.adapter_props().get("Alias", "Pirate Audio")
    print(f"Pairing mode on for {args.seconds // 60} min {args.seconds % 60} s.")
    print(f"On your phone: Settings > Bluetooth > tap \"{name}\", then press A on the Pirate Audio")
    print("when it shows the same 6-digit code as your phone.")


def cmd_stop(bz, _args):
    bz.set(bz.adapter, ADAPTER, "Discoverable", GLib.Variant("b", False))
    bz.set(bz.adapter, ADAPTER, "Pairable", GLib.Variant("b", False))
    print("Pairing mode off.")


def cmd_forget(bz, args):
    targets = [(p, d) for p, d in bz.devices()
               if args.name == "all" or name_of(d).lower() == args.name.lower()]
    if not targets:
        names = ", ".join(name_of(d) for _p, d in bz.devices()) or "none"
        sys.exit(f"No paired phone called \"{args.name}\". Paired: {names}")
    for path, dev in targets:
        bz.call(bz.adapter, ADAPTER, "RemoveDevice", GLib.Variant("(o)", (path,)))
        print(f"Forgot {name_of(dev)}. (Also remove the Pirate Audio from that phone's Bluetooth list.)")


def cmd_name(bz, args):
    new = args.new_name.strip()
    if not re.fullmatch(r"[A-Za-z0-9 ._()'-]{1,40}", new):
        sys.exit("Pick a name of 1-40 letters, numbers, spaces or . _ ( ) ' -")
    bz.set(bz.adapter, ADAPTER, "Alias", GLib.Variant("s", new))
    if os.path.exists(SETTINGS):  # keep the screen program from changing it back on restart
        with open(SETTINGS, encoding="utf-8") as fh:
            text = fh.read()
        text, n = re.subn(r"(?m)^name\s*=.*$", f"name = {new}", text, count=1)
        if n:
            with open(SETTINGS, "w", encoding="utf-8") as fh:
                fh.write(text)
    print(f"Renamed to \"{new}\". Phones that already paired may show the new name after reconnecting.")


# == finding out why the screen or buttons don't work =============================================
APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
ROOT = os.environ.get("PIRATE_TEST_ROOT", "")  # tests only


def _run(cmd, timeout=10):
    try:
        res = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
        return res.returncode, res.stdout.strip()
    except (OSError, subprocess.TimeoutExpired):
        return None, ""


def _config_txt():
    for path in (f"{ROOT}/boot/firmware/config.txt", f"{ROOT}/boot/config.txt"):
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                return path, [ln.split("#", 1)[0].strip() for ln in fh]
        except OSError:
            continue
    return None, []


def _service_groups():
    """Groups the running screen program actually has (they only change when it starts)."""
    _rc, pid = _run(["systemctl", "--user", "show", "-p", "MainPID", "--value", "pirate-bluetooth"])
    if not pid or pid == "0":
        return None
    try:
        with open(f"/proc/{pid}/status", encoding="utf-8") as fh:
            gids = next((ln.split()[1:] for ln in fh if ln.startswith("Groups:")), [])
    except OSError:
        return None
    names = set()
    for gid in gids:
        _rc, line = _run(["getent", "group", gid])
        names.add(line.split(":")[0] if line else gid)
    return names


def cmd_doctor(_args):
    """Checks the usual reasons for a blank screen or dead buttons, and says what to do."""
    fixes = []

    def line(label, value, fix=None):
        print(f"{label + ':':<22}{value}")
        if fix:
            fixes.append(fix)

    model = ""
    try:
        with open(f"{ROOT}/proc/device-tree/model", encoding="utf-8", errors="replace") as fh:
            model = fh.read().strip("\0\n ")
    except OSError:
        pass
    codename = ""
    try:
        with open(f"{ROOT}/etc/os-release", encoding="utf-8") as fh:
            codename = next((ln.split("=", 1)[1].strip().strip('"') for ln in fh if ln.startswith("VERSION_CODENAME=")), "")
    except OSError:
        pass
    line("Pi", f"{model or 'unknown'}, Raspberry Pi OS {codename.capitalize() or '?'}")

    path, lines = _config_txt()
    for want, what in (("dtparam=spi=on", "the screen (SPI)"), ("dtoverlay=hifiberry-dac", "the sound chip"),
                       ("gpio=25=op,dh", "the headphone amp")):
        if path and want not in lines:
            line(want, f"missing from {path}", f"Add '{want}' to {path} (for {what}), or run install.sh again, then reboot.")
    if codename == "trixie" and path and not any(re.match(r"dtoverlay=spi0-[12]cs.*no_miso", ln) for ln in lines):
        line("GPIO9 for the screen", "held by SPI on Trixie",
             "Run install.sh again: it adds 'dtoverlay=spi0-2cs,no_miso' to config.txt. Then reboot.")
    spi = os.path.exists(f"{ROOT}/dev/spidev0.1")
    if spi:
        line("Screen connection", "SPI is on (/dev/spidev0.1)")
    elif "dtparam=spi=on" in lines:
        line("Screen connection", "SPI is set up but not on yet", "Reboot: sudo reboot")
    else:
        line("Screen connection", "SPI is off", "Run install.sh again (it switches SPI on), then reboot.")

    _rc, mine = _run(["id", "-nG"])
    mine = set(mine.split())
    missing = [g for g in ("spi", "gpio") if g not in mine]
    if missing:
        line("Your groups", f"not in {' and '.join(missing)}", "Run install.sh again (it adds your user), then reboot.")
    running = _service_groups()
    active = _run(["systemctl", "--user", "is-active", "pirate-bluetooth"])[1] or "unknown"
    enabled = _run(["systemctl", "--user", "is-enabled", "pirate-bluetooth"])[1] or "unknown"
    line("Screen program", f"{active} ({enabled})",
         None if active == "active" else "Start it: systemctl --user restart pirate-bluetooth (then check again)")
    if running is not None and not missing and not {"spi", "gpio"} <= running:
        line("Its groups", "started before your user joined spi/gpio", "Reboot: sudo reboot")
    _rc, linger = _run(["loginctl", "show-user", os.environ.get("USER", ""), "-p", "Linger", "--value"])
    if linger == "no":
        line("Start at power-on", "off (only starts when you log in)", "Run install.sh again (it turns on 'linger').")

    state = read_state_json("hardware.json")
    if state:
        age = int(time.time() - state.get("at", 0))
        for part, label in (("display", "Screen"), ("buttons", "Buttons")):
            value = state.get(part, "?")
            line(label, "working" if value == "ok" else value,
                 None if value in ("ok", "not in use") else
                 f"{label}: see the reason above; 'pirate-bluetooth screen-test' tries it on its own and shows more.")
        if age > 60 and active == "active":
            print(f"{'':<22}(as of {age // 60} min ago)")
    elif active == "active":
        line("Screen", "the program hasn't reported yet (older version, or just started)")

    argv = _mopidy_execstart()
    own = mopidyconf.runs_own_screen(argv, mopidy_config_files(argv)) if argv else []
    if own:
        line("Mopidy", f"runs its own screen/buttons too ({', '.join(own)})",
             "That's the --keep-pimoroni-screen setup. For the add-on's screen all the time, run install.sh again.")

    rc, holders = _run(["gpioinfo"])
    if rc == 0 and holders:
        users = {}
        for ln in holders.splitlines():  # libgpiod 1: line 13: "GPIO13" "st7789-bl" ...; 2: ... consumer="st7789-bl"
            m = re.match(r"\s*line\s+(\d+):\s+\S+\s+(.*)", ln)
            if not m or int(m.group(1)) not in (5, 6, 9, 13, 16, 20, 24):
                continue
            c = re.search(r'consumer="([^"]*)"', m.group(2)) or re.match(r'"([^"]*)"', m.group(2))
            if c and c.group(1) not in ("", "unused"):
                users[int(m.group(1))] = c.group(1)
        if users:
            line("Pins in use by", ", ".join(f"GPIO{k}: {v}" for k, v in sorted(users.items())))
            ours = ("st7789", "pirate-bluetooth", "lg", "gpiozero")
            others = sorted({v for v in users.values() if not v.startswith(ours)})
            if others:
                fixes.append(f"Another program has some of the Pirate Audio's pins ({', '.join(others)}). Stop it, or "
                             "run install.sh again if it's Mopidy's PiDi/raspberry-gpio.")

    _rc, recent = _run(["journalctl", "--user", "-u", "pirate-bluetooth", "-n", "300", "--no-pager", "-o", "cat"])
    problems = [ln for ln in recent.splitlines()
                if re.search(r"working yet|Drawing failed|Traceback|Error|couldn't start", ln)]
    if problems:
        print("\nRecent problems in its log:")
        for ln in problems[-6:]:
            print("  " + ln[:200])

    net_state = _run(["systemctl", "--user", "is-active", "pirate-network"])[1] or "unknown"
    if net_state != "active":
        line("Wi-Fi hotspot part", net_state, "Start it: systemctl --user restart pirate-network (or run install.sh again)")
    elif not os.path.exists(f"{ROOT}/etc/polkit-1/rules.d/50-pirate-bluetooth-hotspot.rules"):
        line("Hotspot permission", "missing", "Run install.sh again (it lets the add-on switch the hotspot)")
    elif not shutil.which("dnsmasq"):
        line("dnsmasq", "missing (the hotspot needs it)", "sudo apt install dnsmasq-base")
    else:
        hs = ((network.read_status() or {}).get("hotspot") or {})
        line("Wi-Fi hotspot", "on" if hs.get("active") else ("ready" if not hs.get("error") else hs["error"]))

    print()
    if fixes:
        print("What to do:")
        for fix in dict.fromkeys(fixes):
            print("  - " + fix)
    else:
        print("Nothing wrong found. To see the screen and buttons on their own: pirate-bluetooth screen-test")
    print("Full log: pirate-bluetooth logs screen")


def read_state_json(name):
    import json
    try:
        with open(os.path.expanduser(f"~/.local/state/pirate-bluetooth/{name}"), encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        return None


def cmd_screen_test(args):
    """Stop the screen program, draw a test picture and show button presses, then start it again."""
    venv_python = os.path.join(APP_DIR, "venv", "bin", "python")
    if not os.path.exists(venv_python):
        sys.exit("The add-on's Python environment is missing; run install.sh again.")
    cfg = configparser.ConfigParser(interpolation=None)
    cfg.read(SETTINGS)
    y_pin = cfg.get("buttons", "y_pin", fallback="24")
    rotation = cfg.get("display", "rotation", fallback="90")
    was_active = _run(["systemctl", "--user", "is-active", "pirate-bluetooth"])[1] == "active"
    if was_active:
        print("Stopping the screen program for the test...")
        subprocess.run(["systemctl", "--user", "stop", "pirate-bluetooth"])
    try:
        rc = subprocess.run([venv_python, "-m", "pirate_bluetooth.screentest", str(args.seconds), y_pin, rotation],
                            env=dict(os.environ, PYTHONPATH=APP_DIR)).returncode
    finally:
        if was_active:
            print("Starting the screen program again.")
            subprocess.run(["systemctl", "--user", "start", "pirate-bluetooth"])
    if rc:
        print("Something failed: `pirate-bluetooth doctor` checks the usual reasons.")
    sys.exit(rc)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="pirate-bluetooth",
                                     description="Bluetooth controls for the Pirate Audio add-on")
    parser.add_argument("--bus", choices=("system", "session"), default="system", help=argparse.SUPPRESS)
    sub = parser.add_subparsers(dest="cmd")
    sub.add_parser("status", help="show name, pairing mode and paired phones (default)")
    p = sub.add_parser("pair", help="turn on pairing mode so a new phone can find it")
    p.add_argument("seconds", nargs="?", type=int, default=180)
    sub.add_parser("stop", help="turn pairing mode off")
    f = sub.add_parser("forget", help='forget a paired phone ("all" forgets every phone)')
    f.add_argument("name")
    n = sub.add_parser("name", help="change the name phones see")
    n.add_argument("new_name")
    lat = sub.add_parser("latency", help="show or change how far the sound lags behind the phone")
    lat.add_argument("level", nargs="?", choices=list(LATENCY_LEVELS))
    lg = sub.add_parser("logs", help="show the add-on's log (screen, upload page, Bluetooth audio)")
    lg.add_argument("part", nargs="?", choices=list(LOG_PARTS))
    lg.add_argument("-f", "--follow", action="store_true", help="keep showing new lines")
    lg.add_argument("-n", "--lines", type=int, default=60)
    lib = sub.add_parser("library", help="show or switch on Mopidy's music library (Mopidy-Local)")
    lib.add_argument("action", nargs="?", choices=["on"])
    sub.add_parser("doctor", help="find out why the screen or buttons aren't working")
    st = sub.add_parser("screen-test", help="draw a test picture and show button presses")
    st.add_argument("seconds", nargs="?", type=float, default=15)
    hs = sub.add_parser("hotspot", help="show or switch the Pi's own Wi-Fi hotspot (for when it can't join yours)")
    hs.add_argument("action", nargs="?", choices=["on", "off", "auto-on", "auto-off"])
    wf = sub.add_parser("wifi", help="list, add, forget or join the Wi-Fi networks the Pi uses")
    wf.add_argument("action", nargs="?", choices=["list", "add", "forget", "join"], default="list")
    wf.add_argument("name", nargs="?")
    wf.add_argument("password", nargs="?")
    wf.add_argument("--join", action="store_true", help="(add) switch to it right away")
    args = parser.parse_args(argv)

    # These don't need Bluetooth itself
    if args.cmd in ("latency", "logs", "library", "doctor", "screen-test", "hotspot", "wifi"):
        {"latency": cmd_latency, "logs": cmd_logs, "library": cmd_library, "doctor": cmd_doctor,
         "screen-test": cmd_screen_test, "hotspot": cmd_hotspot, "wifi": cmd_wifi}[args.cmd](args)
        return

    try:
        bz = Bluez(args.bus)
        {"pair": cmd_pair, "stop": cmd_stop, "forget": cmd_forget, "name": cmd_name}.get(
            args.cmd, cmd_status)(bz, args)
    except GLib.Error as err:
        sys.exit(f"Bluetooth error: {err.message}")


if __name__ == "__main__":
    main()
