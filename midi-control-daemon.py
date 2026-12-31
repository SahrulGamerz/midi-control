#!/usr/bin/env python3
"""MIDI/Keyboard → PipeWire audio router daemon.
Replaces midi-control.sh with config-file-driven behaviour.
Config: ~/.config/midi-control/config.json
PID:    ~/.cache/midi-control.pid
"""

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from mic_router import MicRouter

CONFIG_PATH = Path.home() / ".config/midi-control/config.json"
PID_FILE    = Path.home() / ".cache/midi-control.pid"

_config: dict = {}
# Separate flags per listener thread — a single shared Event would let
# whichever thread notices it first clear it out from under the other,
# silently starving that thread of the reload.
_reload_flag_midi = threading.Event()
_reload_flag_kb   = threading.Event()
_midi_out = None  # mido output port, used for LED feedback
_midi_key_ui = None  # evdev UInput, used to emit keys triggered by MIDI notes


# ── config ────────────────────────────────────────────────────────────────────

def load_config() -> None:
    global _config
    with open(CONFIG_PATH) as f:
        _config = json.load(f)


def cfg(key, default=None):
    return _config.get(key, default)


def node(role: str) -> str:
    return _config.get("nodes", {}).get(role, "")


# ── helpers ───────────────────────────────────────────────────────────────────

def run(*args) -> None:
    subprocess.run(list(args), stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


# dunstify where available, else the standard notify-send (same flags)
_NOTIFY = shutil.which("dunstify") or shutil.which("notify-send")


def osd(msg: str) -> None:
    if not _NOTIFY:
        return
    t = cfg("osd_timeout_ms", 900)
    subprocess.Popen(
        [_NOTIFY, "-a", "MIDI Control", "-t", str(t), msg],
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )

_KDE_OSD_BUS  = "org.kde.plasmashell"
_KDE_OSD_PATH = "/org/kde/osdService"
_KDE_OSD_IFACE = "org.kde.osdService"

def _kde_osd(method: str, *args) -> bool:
    """Call a KDE OSD service method. Returns True on success."""
    try:
        cmd = ["qdbus6", _KDE_OSD_BUS, _KDE_OSD_PATH,
               f"{_KDE_OSD_IFACE}.{method}", *[str(a) for a in args]]
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return True
    except FileNotFoundError:
        return False

def _is_source(node_name: str) -> bool:
    """True if node_name looks like a PipeWire/ALSA source (mic/input)."""
    return "input" in node_name or node_name == node("mic")

def osd_vol(pct: int, mic: bool = False) -> None:
    """Volume OSD via KDE native OSD — mic=True uses the microphone OSD."""
    if mic:
        if not _kde_osd("microphoneVolumeChanged", pct):
            osd(f"🎙 {pct}%")
    else:
        if not _kde_osd("volumeChanged", pct, 100):
            osd(f"🔊 {pct}%")


def sink_muted(name: str) -> bool:
    r = subprocess.run(["pactl", "get-sink-mute", name], capture_output=True, text=True)
    return "yes" in r.stdout


def source_muted(name: str) -> bool:
    r = subprocess.run(["pactl", "get-source-mute", name], capture_output=True, text=True)
    return "yes" in r.stdout


# ── PipeWire links ────────────────────────────────────────────────────────────

def _pw(op: str, a: str, b: str) -> None:
    cmd = ["pw-link"] + (["-d"] if op == "unlink" else []) + [a, b]
    subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)


_ALL_CHANNEL_PAIRS = [("FL", "FL"), ("FR", "FR"), ("FL", "FR"), ("FR", "FL")]


def _swap_lr(role: str) -> bool:
    return bool(cfg("channel_swap", {}).get(role, False))


def _channel_pairs(role: str) -> list[tuple[str, str]]:
    """(monitor_channel, playback_channel) pairs to CONNECT for a destination role."""
    return [("FL", "FR"), ("FR", "FL")] if _swap_lr(role) else [("FL", "FL"), ("FR", "FR")]


def _unlink_pair(src: str, dst: str) -> None:
    """Disconnect every possible monitor→playback combo, straight or swapped —
    regardless of what channel_swap said at link time, so a stale connection
    never survives a relink after the setting changes."""
    for mc, pc in _ALL_CHANNEL_PAIRS:
        _pw("unlink", f"{src}:monitor_{mc}", f"{dst}:playback_{pc}")


def _unlink_main() -> None:
    _unlink_pair(node("main"), node("headphones"))


def _unlink_aux() -> None:
    aux = node("aux")
    for sink in [node("headphones"), node("speakers")]:
        if sink:
            _unlink_pair(aux, sink)


def _link_main_hp() -> None:
    _unlink_main()
    main = node("main"); hp = node("headphones")
    for mc, pc in _channel_pairs("headphones"):
        _pw("link", f"{main}:monitor_{mc}", f"{hp}:playback_{pc}")


def _link_aux_to(role: str) -> None:
    _unlink_aux()
    aux = node("aux"); sink = node(role)
    if not sink:
        return
    for mc, pc in _channel_pairs(role):
        _pw("link", f"{aux}:monitor_{mc}", f"{sink}:playback_{pc}")


def _link_aux_cava() -> None:
    aux = node("aux"); cava = node("cava")
    if not cava:
        return
    _unlink_pair(aux, cava)
    for mc, pc in _channel_pairs("cava"):
        _pw("link", f"{aux}:monitor_{mc}", f"{cava}:playback_{pc}")


# ── AUX target state ──────────────────────────────────────────────────────────

_aux_target = "headphones"
_aux_lock = threading.Lock()


def _state_file() -> Path:
    return Path(os.path.expanduser(cfg("state_file", "~/.cache/aux-target")))


def _load_aux_target() -> None:
    global _aux_target
    sf = _state_file()
    _aux_target = sf.read_text().strip() if sf.exists() else "headphones"


def _save_aux_target() -> None:
    _state_file().write_text(_aux_target)


def _aux_to_hp() -> None:
    global _aux_target
    _link_aux_to("headphones")
    _aux_target = "headphones"
    _save_aux_target()
    osd("🔀 AUX → Headphones")
    _send_led("aux_switch")


def _aux_to_spk() -> None:
    global _aux_target
    _link_aux_to("speakers")
    _aux_target = "speakers"
    _save_aux_target()
    osd("🔀 AUX → Speakers")
    _send_led("aux_switch")


# ── MIDI LED feedback ─────────────────────────────────────────────────────────

# Each entry returns True when the key's LED should be ON.
_LED_STATE_ACTIONS = {
    "mic_mute":   lambda: not source_muted(node("mic")),
    "hp_mute":    lambda: not sink_muted(node("headphones")),
    "spk_mute":   lambda: not sink_muted(node("speakers")),
    "aux_switch": lambda: _aux_target == "speakers",
}


def _open_midi_out() -> None:
    """(Re)open the MIDI output port used to drive key LEDs."""
    global _midi_out
    if _midi_out is not None:
        try:
            _midi_out.close()
        except Exception:
            pass
        _midi_out = None

    port_name = cfg("midi_port", "")
    if not port_name:
        return
    try:
        import mido
        outs = mido.get_output_names()
        candidate = port_name if port_name in outs else None
        if not candidate:
            prefix = port_name.split(":", 1)[0]
            candidate = next((n for n in outs if n.startswith(prefix)), None)
        if not candidate:
            print(f"[MIDI] No output port matching '{port_name}' — "
                  f"LED feedback disabled", file=sys.stderr, flush=True)
            return
        _midi_out = mido.open_output(candidate)
        print(f"[MIDI] LED feedback via output port: {candidate}", flush=True)
    except Exception as e:
        print(f"[MIDI] Could not open LED output: {e}", file=sys.stderr, flush=True)


def _open_midi_key_ui() -> None:
    """Create the persistent virtual keyboard used to emit keys from MIDI notes."""
    global _midi_key_ui
    if _midi_key_ui is not None:
        return
    try:
        from evdev import UInput, ecodes
        codes: set[int] = set()
        for code, val in ecodes.KEY.items():
            if isinstance(code, int) and code <= ecodes.KEY_MAX:
                codes.add(code)
        _midi_key_ui = UInput({ecodes.EV_KEY: sorted(codes)}, name="midi-ctl:midi-keys")
        print("[MIDI] Virtual key-output device ready", flush=True)
    except Exception as e:
        print(f"[MIDI] Could not create virtual key device: {e}", file=sys.stderr, flush=True)
        _midi_key_ui = None


def _emit_key(key_name: str) -> None:
    """Emit a tap (press+release) of key_name on the virtual keyboard."""
    if _midi_key_ui is None or not key_name:
        return
    try:
        from evdev import ecodes
        code = getattr(ecodes, key_name, None)
        if code is None:
            return
        _midi_key_ui.write(ecodes.EV_KEY, code, 1)
        _midi_key_ui.syn()
        _midi_key_ui.write(ecodes.EV_KEY, code, 0)
        _midi_key_ui.syn()
    except Exception as e:
        print(f"[MIDI] Key emit failed for {key_name}: {e}", file=sys.stderr, flush=True)


def _midi_note_for_action(action: str) -> int | None:
    m = _config.get("midi_map", {}).get(action, {})
    if m.get("type") == "note":
        v = m.get("value", -1)
        return v if v >= 0 else None
    return None


def _send_led(action: str) -> None:
    """Force the key's LED to the correct state.

    Firmware treats note_off as a deterministic reset-to-off and note_on as
    a toggle (not an absolute "set on"). So we always reset to a known-off
    baseline first, then toggle back on only if the desired state is ON —
    this is safe regardless of whatever state the device's LED was
    actually in beforehand (e.g. after a reconnect or app restart).
    """
    global _midi_out
    if _midi_out is None:
        return
    getter = _LED_STATE_ACTIONS.get(action)
    note   = _midi_note_for_action(action)
    if getter is None or note is None:
        return
    try:
        import mido
        _midi_out.send(mido.Message("note_off", note=note, velocity=0))
        if getter():
            _midi_out.send(mido.Message("note_on", note=note, velocity=127))
    except Exception as e:
        print(f"[MIDI] LED send failed (device disconnected?): {e}",
              file=sys.stderr, flush=True)
        try:
            _midi_out.close()
        except Exception:
            pass
        _midi_out = None


def _sync_all_leds() -> None:
    for action in _LED_STATE_ACTIONS:
        _send_led(action)


def _midi_out_available() -> bool:
    port_name = cfg("midi_port", "")
    if not port_name:
        return False
    try:
        import mido
        outs = mido.get_output_names()
        if port_name in outs:
            return True
        prefix = port_name.split(":", 1)[0]
        return any(n.startswith(prefix) for n in outs)
    except Exception:
        return False


def run_led_watchdog() -> None:
    """Detect MIDI device reconnect and resend LED feedback for current state."""
    print("[MIDI] LED watchdog started", flush=True)
    while True:
        time.sleep(3)
        global _midi_out
        if _midi_out is None and _midi_out_available():
            _open_midi_out()
            if _midi_out is not None:
                print("[MIDI] LED output reconnected — resyncing LEDs", flush=True)
                _sync_all_leds()
        elif _midi_out is not None and not _midi_out_available():
            try:
                _midi_out.close()
            except Exception:
                pass
            _midi_out = None
            print("[MIDI] LED output disconnected", flush=True)


# ── actions ───────────────────────────────────────────────────────────────────

def act_prev()  : run("playerctl", "previous")
def act_play()  : run("playerctl", "play-pause")
def act_stop()  : run("playerctl", "stop")
def act_next()  : run("playerctl", "next")


def act_aux_switch():
    with _aux_lock:
        if _aux_target == "headphones":
            _aux_to_spk()
        else:
            _aux_to_hp()


def act_hp_mute():
    hp = node("headphones")
    muted = sink_muted(hp)
    run("pactl", "set-sink-mute", hp, "0" if muted else "1")
    pct = 0 if not muted else (_get_sink_volume_pct(hp) or 0)
    osd_vol(pct)
    _send_led("hp_mute")


def act_spk_mute():
    spk = node("speakers")
    muted = sink_muted(spk)
    run("pactl", "set-sink-mute", spk, "0" if muted else "1")
    pct = 0 if not muted else (_get_sink_volume_pct(spk) or 0)
    osd_vol(pct)
    _send_led("spk_mute")


def act_mic_mute():
    mic = node("mic")
    muted = source_muted(mic)
    run("pactl", "set-source-mute", mic, "0" if muted else "1")
    pct = 0 if not muted else (_get_source_volume_pct(mic) or 0)
    _kde_osd("microphoneVolumeChanged", pct)
    _send_led("mic_mute")


ACTIONS = {
    "prev":       act_prev,
    "play":       act_play,
    "stop":       act_stop,
    "next":       act_next,
    "aux_switch": act_aux_switch,
    "hp_mute":    act_hp_mute,
    "spk_mute":   act_spk_mute,
    "mic_mute":   act_mic_mute,
}

_LEGACY_VOL_ROLES = {"hp_vol": "headphones", "spk_vol": "speakers", "aux_vol": "aux"}


def _vol_target(action: str) -> str:
    """Resolve the PipeWire node name for a CC volume action.

    target_node in config can be:
      - a role name  ("headphones", "speakers", "aux", "main", …) → resolved via nodes config
      - a raw node   ("alsa_output.pci-…")                        → used directly
      - absent       → falls back to legacy role derived from action key
    """
    mapping = _config.get("midi_map", {}).get(action, {})
    target  = mapping.get("target_node", "")
    if not target:
        target = _LEGACY_VOL_ROLES.get(action, "")
    resolved = node(target)          # returns "" if target is not a role name
    return resolved if resolved else target


# ── volume smoothing ──────────────────────────────────────────────────────────

_vol_state: dict = {}


def smooth_volume(action: str, value: int) -> None:
    sm = cfg("smoothing", {})
    deadzone = sm.get("cc_deadzone", 2)
    interval = sm.get("apply_interval_ms", 60)
    step     = sm.get("vol_step", 2)

    st = _vol_state.setdefault(action, {"last": -1, "last_applied": "", "last_time": 0})
    last = st["last"] if st["last"] >= 0 else value

    if abs(value - last) >= deadzone:
        now = int(time.time() * 1000)
        if now - st["last_time"] >= interval:
            vol = (value * 100 // 127 // step) * step
            vol_s = str(vol)
            if vol_s != st["last_applied"]:
                if action.startswith("__appvol_"):
                    idx = int(action.split("_")[-1])
                    entries = cfg("app_vol_map", [])
                    if idx < len(entries):
                        _set_app_volumes(entries[idx].get("apps", []), vol)
                else:
                    sink = _vol_target(action)
                    if sink:
                        if _is_source(sink):
                            run("pactl", "set-source-volume", sink, f"{vol}%")
                        else:
                            run("pactl", "set-sink-volume", sink, f"{vol}%")
                        _vol_osd(vol, sink)
                st["last_applied"] = vol_s
                st["last_time"] = now
    st["last"] = value


# ── MIDI maps ─────────────────────────────────────────────────────────────────

def _get_sink_inputs() -> list[dict]:
    """Return [{index, name, binary}] for all active sink-input streams."""
    try:
        r = subprocess.run(
            ["pactl", "-f", "json", "list", "sink-inputs"],
            capture_output=True, text=True, timeout=3,
        )
        result = []
        for item in json.loads(r.stdout):
            props = item.get("properties", {})
            name   = props.get("application.name", "").strip('"')
            binary = props.get("application.process.binary", "").strip('"')
            result.append({"index": item.get("index", -1), "name": name, "binary": binary})
        return result
    except Exception:
        return []


def _set_app_volumes(apps: list[str], vol_pct: int) -> None:
    lower = {a.lower() for a in apps}
    for si in _get_sink_inputs():
        if si["name"].lower() in lower or si["binary"].lower() in lower:
            run("pactl", "set-sink-input-volume", str(si["index"]), f"{vol_pct}%")
    osd_vol(vol_pct)


def _build_midi_maps() -> tuple[dict, dict, dict]:
    note_map:     dict[int, str] = {}
    cc_map:       dict[int, str] = {}
    note_key_map: dict[int, str] = {}
    for action, mapping in cfg("midi_map", {}).items():
        v = mapping.get("value", -1)
        if v < 0:
            continue
        if mapping.get("type") == "note":
            note_map[v] = action
        elif mapping.get("type") == "cc":
            cc_map[v] = action
    # App volume entries (keyed as __appvol_<index> internally)
    for i, entry in enumerate(cfg("app_vol_map", [])):
        cc_num = entry.get("cc", -1)
        if 0 <= cc_num <= 127:
            cc_map[cc_num] = f"__appvol_{i}"
    # Custom MIDI note → keyboard key emission
    for entry in cfg("midi_key_map", []):
        note = entry.get("note", -1)
        key  = entry.get("key", "")
        if 0 <= note <= 127 and key:
            note_key_map[note] = key
    return note_map, cc_map, note_key_map


# ── MIDI loop ─────────────────────────────────────────────────────────────────

def run_midi() -> None:
    import mido  # only available inside venv

    note_map, cc_map, note_key_map = _build_midi_maps()
    port_name = cfg("midi_port", "")
    print(f"[MIDI] Opening port: {port_name}", flush=True)

    while True:
        try:
            with mido.open_input(port_name) as port:
                for msg in port:
                    if _reload_flag_midi.is_set():
                        _reload_flag_midi.clear()
                        load_config()
                        note_map, cc_map, note_key_map = _build_midi_maps()
                        port_name = cfg("midi_port", "")
                        _open_midi_out()
                        _sync_all_leds()
                        print("[MIDI] Config reloaded", flush=True)

                    if msg.type == "note_on" and msg.velocity > 0:
                        action = note_map.get(msg.note)
                        if action in ACTIONS:
                            ACTIONS[action]()
                        else:
                            key = note_key_map.get(msg.note)
                            if key:
                                _emit_key(key)

                    elif msg.type == "control_change":
                        action = cc_map.get(msg.control)
                        if action:
                            smooth_volume(action, msg.value)

        except Exception as e:
            print(f"[MIDI] Error: {e} — retrying in 2s", file=sys.stderr, flush=True)
            time.sleep(2)


# ── keyboard volume step ──────────────────────────────────────────────────────

def _get_sink_volume_pct(sink: str) -> int | None:
    try:
        r = subprocess.run(["pactl", "get-sink-volume", sink],
                           capture_output=True, text=True, timeout=2)
        for token in r.stdout.split():
            if token.endswith("%"):
                return int(token.rstrip("%"))
    except Exception:
        pass
    return None


def _get_source_volume_pct(source: str) -> int | None:
    try:
        r = subprocess.run(["pactl", "get-source-volume", source],
                           capture_output=True, text=True, timeout=2)
        for token in r.stdout.split():
            if token.endswith("%"):
                return int(token.rstrip("%"))
    except Exception:
        pass
    return None


def _vol_osd(pct: int | None, sink: str = "") -> None:
    if pct is not None:
        osd_vol(pct, mic=_is_source(sink))


def _kb_vol_step(target_node: str, step: int) -> None:
    resolved = node(target_node) or target_node
    if not resolved:
        return
    is_mic = _is_source(resolved)
    change = f"+{step}%" if step > 0 else f"{step}%"
    if is_mic:
        run("pactl", "set-source-volume", resolved, change)
        _vol_osd(_get_source_volume_pct(resolved), resolved)
    else:
        run("pactl", "set-sink-volume", resolved, change)
        _vol_osd(_get_sink_volume_pct(resolved), resolved)


# ── keyboard helpers ──────────────────────────────────────────────────────────

def _kb_handled_set(key_map: dict, key_vol: list) -> set[str]:
    """Key names the daemon intercepts — everything else is passed through."""
    s = set(key_map.keys())
    for entry in key_vol:
        if entry.get("key_up"):
            s.add(entry["key_up"])
        if entry.get("key_down"):
            s.add(entry["key_down"])
    return s


def _kb_device_paths() -> list[str]:
    """Merge keyboard_devices list + legacy keyboard_device string, deduplicated."""
    paths: list[str] = list(cfg("keyboard_devices", []))
    legacy = cfg("keyboard_device", "")
    if legacy and legacy not in paths:
        paths.insert(0, legacy)
    return [p for p in paths if p]


# ── keyboard loop (evdev multi-device, select-based, UInput passthrough) ──────

def run_keyboard() -> None:
    from evdev import InputDevice, UInput, ecodes
    import select as _select

    print("[KB] Starting keyboard listener", flush=True)

    while True:
        paths     = _kb_device_paths()
        key_map   = {v: k for k, v in cfg("key_map", {}).items()}
        key_vol   = cfg("key_vol", [])
        exclusive = cfg("keyboard_exclusive_grab", False)
        handled   = _kb_handled_set(key_map, key_vol)

        devices:   list[InputDevice]  = []
        ui_by_fd:  dict[int, UInput]  = {}

        try:
            for path in paths:
                try:
                    dev = InputDevice(path)
                    if exclusive:
                        dev.grab()
                        try:
                            ui = UInput.from_device(dev, name=f"midi-ctl:{dev.name[:25]}")
                            ui_by_fd[dev.fd] = ui
                        except Exception as e:
                            print(f"[KB] UInput for '{dev.name}': {e}", file=sys.stderr, flush=True)
                    devices.append(dev)
                    print(f"[KB] {'Grabbed' if exclusive else 'Opened'}: {dev.name}", flush=True)
                except Exception as e:
                    print(f"[KB] Cannot open {path}: {e}", file=sys.stderr, flush=True)

            if not devices:
                print("[KB] No devices opened — retrying in 2s", file=sys.stderr, flush=True)
                time.sleep(2)
                continue

            while True:
                if _reload_flag_kb.is_set():
                    _reload_flag_kb.clear()
                    load_config()
                    handled = _kb_handled_set(
                        {v: k for k, v in cfg("key_map", {}).items()},
                        cfg("key_vol", []),
                    )
                    _open_midi_out()
                    _sync_all_leds()
                    print("[KB] Config reloaded — reconnecting to apply changes", flush=True)
                    break  # re-open all devices (grab/paths may have changed)

                readable, _, _ = _select.select(devices, [], [], 0.5)
                for dev in readable:
                    ui = ui_by_fd.get(dev.fd)
                    try:
                        for event in dev.read():
                            # Forward non-key events for clean passthrough sync
                            if event.type != ecodes.EV_KEY:
                                if ui:
                                    ui.write_event(event)
                                continue

                            raw = ecodes.KEY.get(event.code, "")
                            kns: list[str] = raw if isinstance(raw, list) else ([raw] if raw else [])

                            is_press  = event.value == 1
                            is_repeat = event.value == 2
                            is_ours   = any(kn in handled for kn in kns)

                            if is_ours:
                                if is_press:
                                    for kn in kns:
                                        action = key_map.get(kn)
                                        if action in ACTIONS:
                                            ACTIONS[action]()
                                if is_press or is_repeat:
                                    for entry in key_vol:
                                        ku   = entry.get("key_up", "")
                                        kd   = entry.get("key_down", "")
                                        tgt  = entry.get("target_node", "")
                                        step = int(entry.get("step", 5))
                                        for kn in kns:
                                            if ku and kn == ku:
                                                _kb_vol_step(tgt, step)
                                            elif kd and kn == kd:
                                                _kb_vol_step(tgt, -step)
                                # Consumed — pass through nothing (not even release)
                            else:
                                if ui:
                                    ui.write_event(event)  # press, repeat, release all forwarded

                    except OSError as e:
                        # Device node gone (unplug/reconnect) — a stale fd reports
                        # "readable" on every select() with no data to read, which
                        # busy-loops the thread at 100% CPU instead of blocking.
                        # Break out to reopen all devices against current paths.
                        print(f"[KB] Device '{dev.name}' error: {e} — reconnecting", file=sys.stderr, flush=True)
                        raise

        except Exception as e:
            print(f"[KB] Error: {e} — retrying in 2s", file=sys.stderr, flush=True)
            time.sleep(2)
        finally:
            for ui in ui_by_fd.values():
                try:
                    ui.close()
                except Exception:
                    pass
            for dev in devices:
                try:
                    dev.close()
                except Exception:
                    pass


# ── init & cleanup ────────────────────────────────────────────────────────────

def setup() -> None:
    _load_aux_target()
    _open_midi_out()
    _open_midi_key_ui()
    delay = cfg("startup_delay_s", 0)
    if delay > 0:
        print(f"[Daemon] Startup delay {delay}s …", flush=True)
        time.sleep(delay)
    _link_main_hp()
    _link_aux_cava()
    initial = cfg("aux_target", _aux_target)
    if initial == "speakers":
        _aux_to_spk()
    else:
        _aux_to_hp()
    _sync_all_leds()
    print("[Daemon] Audio routes initialised", flush=True)


def cleanup() -> None:
    print("[Daemon] Cleanup — unlinking AUX", flush=True)
    _unlink_aux()
    if _midi_out is not None:
        try:
            _midi_out.close()
        except Exception:
            pass
    if _midi_key_ui is not None:
        try:
            _midi_key_ui.close()
        except Exception:
            pass


# ── signal handlers ───────────────────────────────────────────────────────────

def _on_sighup(sig, frame):
    print("[Daemon] SIGHUP — will reload config on next event", flush=True)
    _reload_flag_midi.set()
    _reload_flag_kb.set()


def _on_sigusr1(sig, frame):
    # GUI wrote a new AUX target to the state file. Relink off the signal
    # handler (pw-link calls block) and under the same lock as act_aux_switch.
    def apply():
        global _aux_target
        with _aux_lock:
            _load_aux_target()
            if _aux_target == "speakers":
                _aux_to_spk()
            else:
                _aux_to_hp()
    threading.Thread(target=apply, daemon=True, name="aux-from-gui").start()


def _on_sigterm(sig, frame):
    cleanup()
    PID_FILE.unlink(missing_ok=True)
    sys.exit(0)


# ── main ──────────────────────────────────────────────────────────────────────

if __name__ == "__main__":
    Path.home().joinpath(".cache").mkdir(exist_ok=True)
    PID_FILE.write_text(str(os.getpid()))

    signal.signal(signal.SIGHUP,  _on_sighup)
    signal.signal(signal.SIGTERM, _on_sigterm)
    signal.signal(signal.SIGUSR1, _on_sigusr1)

    try:
        load_config()
        setup()

        led_t = threading.Thread(target=run_led_watchdog, daemon=True, name="led-watchdog")
        led_t.start()

        threading.Thread(target=MicRouter(lambda: node("mic")).run,
                         daemon=True, name="mic-router").start()

        mode = cfg("input_mode", "KEYBOARD")
        print(f"[Daemon] Input mode: {mode}", flush=True)
        if mode == "BOTH":
            midi_t = threading.Thread(target=run_midi,     daemon=True, name="midi")
            kb_t   = threading.Thread(target=run_keyboard, daemon=True, name="keyboard")
            midi_t.start()
            kb_t.start()
            print("[Daemon] Both MIDI and Keyboard listeners active", flush=True)
            # A plain Event().wait() with no timeout can miss/delay SIGTERM
            # delivery in CPython (signals are only checked between bytecode
            # instructions, and an untimed C-level wait doesn't yield often
            # enough) — a short-timeout loop stays responsive to shutdown.
            while True:
                time.sleep(1)
        elif mode == "MIDI":
            run_midi()
        else:
            run_keyboard()
    except KeyboardInterrupt:
        pass
    finally:
        cleanup()
        PID_FILE.unlink(missing_ok=True)
