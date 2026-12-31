"""First-run / new-PC setup for MIDI Control: system checks and their fixes.

Everything here is Qt-free so it can be reused from the GUI (Setup tab) or a
script. run_checks() returns Check rows; each failing row may carry a fix
step that the GUI runs (in a worker thread) via run_fixes().

Files this app manages — written from templates here, safe to regenerate:
    ~/.config/pipewire/pipewire.conf.d/15-midi-control-clock.conf
    ~/.config/pipewire/pipewire.conf.d/16-midi-control-virtual-sinks.conf
    ~/.config/pipewire/pipewire.conf.d/20-virt-eq.conf            (audio_eq.py)
    ~/.config/pipewire/pipewire-pulse.conf.d/15-midi-control-clock.conf
    ~/.config/wireplumber/wireplumber.conf.d/99-midi-control-devices.conf
    ~/.config/systemd/user/midi-control-daemon.service
    ~/.local/share/applications/midi-control.desktop, virt-eq.desktop
"""
from __future__ import annotations

import grp
import json
import os
import re
import shutil
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

APP_DIR     = Path(__file__).resolve().parent
HOME        = Path.home()
CONFIG_PATH = HOME / ".config/midi-control/config.json"
VENV        = HOME / ".venv-midi"
VENV_PYTHON = VENV / "bin/python"
PW_DIR      = HOME / ".config/pipewire/pipewire.conf.d"
PULSE_DIR   = HOME / ".config/pipewire/pipewire-pulse.conf.d"
WP_DIR      = HOME / ".config/wireplumber/wireplumber.conf.d"
WP_LUA_DIR  = HOME / ".config/wireplumber/main.lua.d"
UNIT_DIR    = HOME / ".config/systemd/user"
APPS_DIR    = HOME / ".local/share/applications"
BACKUP_DIR  = APP_DIR / "backup"

CLOCK_CONF  = PW_DIR / "15-midi-control-clock.conf"
SINKS_CONF  = PW_DIR / "16-midi-control-virtual-sinks.conf"
EQ_CONF     = PW_DIR / "20-virt-eq.conf"
PULSE_CONF  = PULSE_DIR / "15-midi-control-clock.conf"
DEV_CONF    = WP_DIR / "99-midi-control-devices.conf"
UNIT_NAME   = "midi-control-daemon.service"
UNIT_FILE   = UNIT_DIR / UNIT_NAME
MANAGED     = {CLOCK_CONF, SINKS_CONF, EQ_CONF, PULSE_CONF, DEV_CONF}

VENV_PACKAGES = ["mido", "python-rtmidi", "evdev"]

BUS_DESCRIPTIONS = {"main": "Virtual Output", "aux": "Virtual Aux Output"}

# Audio defaults for a fresh install; an existing system is adopted from its
# live PipeWire settings instead (see audio_settings_from_live()).
DEFAULT_AUDIO = {
    "sample_rate":      48000,
    "adaptive_rate":    True,
    "quantum":          1024,
    "min_quantum":      32,
    "max_quantum":      2048,
    "resample_quality": 10,
    "devices":          {},      # role -> {"rate": "auto"|int, "format": "auto"|str}
}

RATE_FAMILY = [44100, 48000, 88200, 96000, 176400, 192000, 352800, 384000]


# ── small helpers ─────────────────────────────────────────────────────────────

def sh(*cmd: str, timeout: float = 10) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(list(cmd), capture_output=True, text=True, timeout=timeout)
    except (FileNotFoundError, subprocess.TimeoutExpired) as e:
        return subprocess.CompletedProcess(list(cmd), 127, "", str(e))


def have(binary: str) -> bool:
    return shutil.which(binary) is not None


def pactl_json(*what: str) -> list:
    r = sh("pactl", "-f", "json", "list", *what, timeout=3)
    try:
        return json.loads(r.stdout or "[]")
    except json.JSONDecodeError:
        return []


def live_node_names() -> set[str]:
    return {s["name"] for s in pactl_json("sinks")} | {s["name"] for s in pactl_json("sources")}


def pw_settings() -> dict[str, str]:
    """Current values of PipeWire's 'settings' metadata (clock.rate, …)."""
    out = sh("pw-metadata", "-n", "settings", "0", timeout=3).stdout
    return dict(re.findall(r"key:'([^']+)' value:'([^']*)'", out))


# ── distro packages ───────────────────────────────────────────────────────────

# logical package -> name per package manager (None = part of something else)
PACKAGES = {
    "pipewire":       {"pacman": "pipewire",       "apt": "pipewire",         "dnf": "pipewire"},
    "pipewire-pulse": {"pacman": "pipewire-pulse", "apt": "pipewire-pulse",   "dnf": "pipewire-pulseaudio"},
    "wireplumber":    {"pacman": "wireplumber",    "apt": "wireplumber",      "dnf": "wireplumber"},
    "pw-tools":       {"pacman": "pipewire",       "apt": "pipewire-bin",     "dnf": "pipewire-utils"},
    "pulse-tools":    {"pacman": "libpulse",       "apt": "pulseaudio-utils", "dnf": "pulseaudio-utils"},
    "playerctl":      {"pacman": "playerctl",      "apt": "playerctl",        "dnf": "playerctl"},
    "notify":         {"pacman": "libnotify",      "apt": "libnotify-bin",    "dnf": "libnotify"},
    "python-venv":    {"pacman": None,             "apt": "python3-venv",     "dnf": None},
}


def package_manager() -> str | None:
    for pm, binary in (("pacman", "pacman"), ("apt", "apt-get"), ("dnf", "dnf")):
        if have(binary):
            return pm
    return None


def install_command(logical: list[str]) -> list[str] | None:
    """Root command (run through pkexec) installing the given logical packages."""
    pm = package_manager()
    if not pm:
        return None
    names = sorted({PACKAGES[p][pm] for p in logical if PACKAGES[p][pm]})
    if not names:
        return None
    if pm == "pacman":
        return ["pacman", "-S", "--needed", "--noconfirm", *names]
    if pm == "apt":
        return ["sh", "-c", "apt-get update && apt-get install -y " + " ".join(names)]
    return ["dnf", "install", "-y", *names]


# ── check model ───────────────────────────────────────────────────────────────

Log = Callable[[str], None]


@dataclass
class Check:
    key: str
    title: str
    status: str                       # "ok" | "warn" | "fail"
    detail: str = ""
    fix: Callable[[Log], None] | None = None
    fix_label: str = "Fix"
    packages: list[str] = field(default_factory=list)   # batched into one install
    restart_audio: bool = False       # fix needs a PipeWire restart afterwards
    gui_action: str | None = None     # e.g. "open:nodes" — handled by the GUI

    @property
    def fixable(self) -> bool:
        return self.status != "ok" and bool(self.fix or self.packages or self.gui_action)


# ── individual checks ─────────────────────────────────────────────────────────

_TOOL_GROUPS = [
    # logical package, binaries, severity if missing, what it is for
    ("pipewire",    ["pipewire"],                          "fail", "audio server"),
    ("wireplumber", ["wireplumber"],                       "fail", "session manager"),
    ("pw-tools",    ["pw-link", "pw-dump", "pw-cli", "pw-metadata", "pw-top"], "fail",
     "routing, EQ control, dropout detection"),
    ("pulse-tools", ["pactl", "parec"],                    "fail", "volumes, mutes, level meters"),
    ("playerctl",   ["playerctl"],                         "warn", "media keys (play/next/prev)"),
]


def check_tools() -> list[Check]:
    rows = []
    for pkg, bins, sev, why in _TOOL_GROUPS:
        missing = [b for b in bins if not have(b)]
        rows.append(Check(
            f"tool:{pkg}", f"{pkg} — {why}", sev if missing else "ok",
            f"missing: {', '.join(missing)}" if missing else ", ".join(bins),
            packages=[pkg] if missing else [], fix_label="Install"))
    notify = have("dunstify") or have("notify-send")
    rows.append(Check("tool:notify", "notifications — on-screen messages", "ok" if notify else "warn",
                      "dunstify / notify-send" if notify else "missing: notify-send",
                      packages=[] if notify else ["notify"], fix_label="Install"))
    return rows


def check_pulse_server() -> Check:
    r = sh("pactl", "info", timeout=3)
    on_pw = "PipeWire" in r.stdout
    if r.returncode == 0 and on_pw:
        return Check("svc:pulse", "PulseAudio compatibility (pipewire-pulse) running", "ok",
                     re.search(r"Server Name: (.*)", r.stdout).group(1))
    detail = "pactl can't reach a server" if r.returncode else "server is not PipeWire"
    return Check("svc:pulse", "PulseAudio compatibility (pipewire-pulse) running", "fail", detail,
                 fix=_fix_enable_audio_services, packages=["pipewire-pulse"], fix_label="Enable")


def _fix_enable_audio_services(log: Log) -> None:
    r = sh("systemctl", "--user", "enable", "--now",
           "pipewire.socket", "pipewire-pulse.socket", "wireplumber.service", timeout=30)
    log(r.stdout + r.stderr or "enabled pipewire, pipewire-pulse, wireplumber")


def check_audio_services() -> Check:
    units = ["pipewire.service", "pipewire-pulse.service", "wireplumber.service"]
    down = [u for u in units if sh("systemctl", "--user", "is-active", u).stdout.strip() != "active"]
    return Check("svc:audio", "PipeWire user services active", "fail" if down else "ok",
                 f"not active: {', '.join(down)}" if down else "pipewire, pipewire-pulse, wireplumber",
                 fix=_fix_enable_audio_services if down else None, fix_label="Start")


def check_venv() -> Check:
    if not VENV_PYTHON.exists():
        return Check("venv", f"Daemon Python env ({VENV})", "fail", "not created",
                     fix=_fix_venv, fix_label="Create",
                     packages=["python-venv"] if not have("uv") else [])
    mods = {"mido": "mido", "python-rtmidi": "rtmidi", "evdev": "evdev"}
    r = sh(str(VENV_PYTHON), "-c",
           "import importlib.util as u, sys; "
           f"print(' '.join(p for p, m in {mods!r}.items() if not u.find_spec(m)))")
    missing = r.stdout.split() if r.returncode == 0 else list(mods)
    return Check("venv", f"Daemon Python env ({VENV})", "fail" if missing else "ok",
                 f"missing: {', '.join(missing)}" if missing else ", ".join(mods),
                 fix=_fix_venv if missing else None, fix_label="Install")


def _fix_venv(log: Log) -> None:
    if have("uv"):
        steps = [["uv", "venv", "--allow-existing", str(VENV)],
                 ["uv", "pip", "install", "--python", str(VENV_PYTHON), *VENV_PACKAGES]]
    else:
        steps = [["python3", "-m", "venv", str(VENV)],
                 [str(VENV_PYTHON), "-m", "pip", "install", "--upgrade", *VENV_PACKAGES]]
    for cmd in steps:
        log("$ " + " ".join(cmd))
        r = sh(*cmd, timeout=600)
        log((r.stdout + r.stderr).strip())
        if r.returncode:
            raise RuntimeError(f"{cmd[0]} failed ({r.returncode})")


def check_input_access(cfg: dict) -> Check:
    in_group = "input" in {grp.getgrgid(g).gr_name for g in os.getgroups()}
    uinput_ok = os.access("/dev/uinput", os.W_OK)
    kb_paths = cfg.get("keyboard_devices") or [cfg.get("keyboard_device", "")]
    uses_kb = cfg.get("input_mode", "MIDI") in ("KEYBOARD", "BOTH")
    unreadable = [p for p in kb_paths if uses_kb and p and Path(p).exists() and not os.access(p, os.R_OK)]
    problems = []
    if not uinput_ok:
        problems.append("/dev/uinput not writable (virtual key output)")
    if unreadable:
        problems.append(f"{len(unreadable)} keyboard device(s) not readable")
    if not problems:
        return Check("perm:input", "Input device access (keyboard grab, virtual keys)", "ok",
                     "user can read keyboards and write /dev/uinput")
    user = os.environ.get("USER") or Path.home().name
    detail = "; ".join(problems)
    if in_group:
        detail += " — you are in 'input' already: log out and back in"
        return Check("perm:input", "Input device access (keyboard grab, virtual keys)", "warn", detail)

    def fix(log: Log):
        _root(["usermod", "-aG", "input", user], log)
        log("Added to group 'input'. Log out and back in for it to take effect.")
    return Check("perm:input", "Input device access (keyboard grab, virtual keys)", "fail", detail,
                 fix=fix, fix_label="Add to group")


def check_config_file() -> Check:
    return Check("config", "App config (~/.config/midi-control/config.json)",
                 "ok" if CONFIG_PATH.exists() else "fail",
                 str(CONFIG_PATH) if CONFIG_PATH.exists() else "not created yet — defaults in use",
                 gui_action=None if CONFIG_PATH.exists() else "save-config", fix_label="Create")


# ── PipeWire config: conflicts, virtual sinks, EQ, clock ─────────────────────

@dataclass
class Conflict:
    path: Path
    reason: str
    severity: str        # "fail" (breaks things) | "warn" (redundant / overridden)
    kind: str = ""       # "sinks" | "clock" | "device" | "lua"
    movable: bool = True


def _foreign(d: Path, pattern: str = "*.conf") -> list[Path]:
    return sorted(p for p in d.glob(pattern) if p.is_file() and p not in MANAGED) if d.is_dir() else []


def find_conflicts(cfg: dict) -> list[Conflict]:
    nodes = cfg.get("nodes", {})
    buses = [nodes.get("main", ""), nodes.get("aux", "")]
    out: list[Conflict] = []
    clock_keys = re.compile(r"default\.clock\.(rate|allowed-rates|quantum|min-quantum|max-quantum)\s*=")
    for d, ours in ((PW_DIR, CLOCK_CONF), (PULSE_DIR, PULSE_CONF)):
        for p in _foreign(d):
            text = p.read_text(errors="replace")
            dupes = [b for b in buses if b and re.search(
                rf'node\.name\s*=\s*"?{re.escape(b)}"?\s', text) and "null-audio-sink" in text]
            if dupes and d == PW_DIR:
                # only a real duplicate once the managed sinks file exists
                out.append(Conflict(p, f"creates {', '.join(dupes)} — duplicates the managed virtual sinks"
                                    if SINKS_CONF.exists() else
                                    f"defines {', '.join(dupes)} by hand (Setup can take them over)",
                                    "fail" if SINKS_CONF.exists() else "warn", kind="sinks"))
                continue
            if clock_keys.search(text) or re.search(r"resample\.quality\s*=", text):
                # conf.d loads in name order; last one wins — but only matters
                # once the managed clock file exists
                beats_ours = p.name > ours.name and ours.exists()
                out.append(Conflict(
                    p, "sets clock/resampler values that OVERRIDE the Audio tab" if beats_ours
                    else "sets clock/resampler values (the Audio tab's file replaces this)",
                    "fail" if beats_ours else "warn", kind="clock"))
    for p in _foreign(WP_DIR):
        text = p.read_text(errors="replace")
        if re.search(r"audio\.(rate|format)\s*=", text):
            out.append(Conflict(p, "pins device audio.rate/format — the Audio tab's device rules load after "
                                   "it and win, but other rules in it are kept (file not moved)",
                                "warn", kind="device", movable=False))
    wp = sh("wireplumber", "--version").stdout
    if re.search(r"libwireplumber 0\.([5-9]|\d\d)", wp):
        for p in _foreign(WP_LUA_DIR, "*.lua"):
            out.append(Conflict(p, "Lua config — ignored by WirePlumber 0.5+ (does nothing)", "warn",
                                kind="lua"))
    return out


def move_conflicts(cfg: dict, log: Log, only_sinks: bool = False) -> None:
    """Move movable conflicting files into backup/ (kept, not deleted)."""
    dest = BACKUP_DIR / time.strftime("pipewire-configs-%Y%m%d-%H%M%S")
    for c in find_conflicts(cfg):
        if not c.movable or (only_sinks and c.kind != "sinks"):
            continue
        target = dest / c.path.relative_to(HOME / ".config")
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(c.path), target)
        log(f"moved {c.path} → {target}")


def check_conflicts(cfg: dict) -> Check:
    conflicts = find_conflicts(cfg)
    movable = [c for c in conflicts if c.movable]
    if not conflicts:
        return Check("pw:conflicts", "No conflicting hand-written PipeWire configs", "ok", "none found")
    status = "fail" if any(c.severity == "fail" for c in conflicts) else "warn"
    detail = "\n".join(f"• {c.path.name}: {c.reason}" for c in conflicts)

    def fix(log: Log):
        move_conflicts(cfg, log)
    return Check("pw:conflicts", f"{len(conflicts)} hand-written PipeWire config(s) overlap this app",
                 status, detail, fix=fix if movable else None, fix_label="Move to backup",
                 restart_audio=True)


def effective_audio(cfg: dict) -> dict:
    """cfg["audio"], adopting the live PipeWire values the first time."""
    if not cfg.get("audio"):
        cfg["audio"] = audio_settings_from_live()
    return {**DEFAULT_AUDIO, **cfg["audio"]}


def render_virtual_sinks(cfg: dict) -> str:
    audio = effective_audio(cfg)
    nodes = cfg.get("nodes", {})
    blocks = []
    for role in ("main", "aux"):
        name = nodes.get(role)
        if not name:
            continue
        blocks.append(f"""\
    {{
        factory = adapter
        args = {{
            factory.name            = support.null-audio-sink
            node.name               = "{name}"
            node.description        = "{BUS_DESCRIPTIONS[role]}"
            media.class             = "Audio/Sink"
            audio.position          = [ FL FR ]
            audio.channels          = 2
            # Mix bus runs at the Audio tab's sample rate; everything else is
            # converted once on the way in / out (resample.quality applies).
            audio.rate              = {audio['sample_rate']}
            monitor.channel-volumes = true
            monitor.passthrough     = true
            channelmix.normalize    = true
            adapter.auto-port-config = false
            # Never suspend: the daemon's monitor links must stay up.
            node.pause-on-idle      = false
            session.suspend-timeout-seconds = 0
        }}
    }}""")
    return ("# Managed by MIDI Control (Setup / Audio tab) — regenerated, don't edit by hand.\n"
            "context.objects = [\n" + "\n".join(blocks) + "\n]\n")


def allowed_rates(audio: dict) -> list[int]:
    rate = audio["sample_rate"]
    if not audio.get("adaptive_rate", True):
        return [rate]
    return [r for r in RATE_FAMILY if r <= rate] or [rate]


def render_clock(audio: dict, pulse: bool = False) -> str:
    a = {**DEFAULT_AUDIO, **audio}
    rates = " ".join(str(r) for r in allowed_rates(a))
    quantum = "" if pulse else f"""
    default.clock.quantum       = {a['quantum']}
    default.clock.min-quantum   = {a['min_quantum']}
    default.clock.max-quantum   = {a['max_quantum']}"""
    return f"""\
# Managed by MIDI Control (Audio tab) — regenerated, don't edit by hand.
context.properties = {{
    default.clock.rate          = {a['sample_rate']}
    default.clock.allowed-rates = [ {rates} ]{quantum}
}}

stream.properties = {{
    resample.quality = {a['resample_quality']}
}}
"""


def render_device_rules(rules: dict[str, dict]) -> str:
    """rules: node name -> {"audio.rate": int, "audio.format": str}."""
    blocks = []
    for node, props in rules.items():
        upd = " ".join(f'{k} = {json.dumps(v)}' for k, v in props.items())
        blocks.append(f"""\
  {{
    matches = [ {{ node.name = "{node}" }} ]
    actions = {{ update-props = {{ {upd} }} }}
  }}""")
    return ("# Managed by MIDI Control (Audio tab) — regenerated, don't edit by hand.\n"
            "# Loads after other 99-* files so these per-device formats win.\n"
            "monitor.alsa.rules = [\n" + "\n".join(blocks) + "\n]\n")


def _fix_sinks(cfg: dict, log: Log) -> None:
    move_conflicts(cfg, log, only_sinks=True)      # never run two definitions
    _write(SINKS_CONF, render_virtual_sinks(cfg), log)


def check_virtual_sinks(cfg: dict, live: set[str]) -> Check:
    nodes = cfg.get("nodes", {})
    buses = [nodes.get("main"), nodes.get("aux")]
    missing = [b for b in buses if b and b not in live]
    managed = SINKS_CONF.exists()
    if not missing and managed:
        return Check("pw:sinks", "Virtual sinks (MAIN / AUX buses)", "ok", ", ".join(filter(None, buses)))
    if not missing:
        return Check("pw:sinks", "Virtual sinks (MAIN / AUX buses)", "warn",
                     "present, but defined by a hand-written config (not managed — sample rate "
                     "setting won't apply to them)", fix=lambda log: _fix_sinks(cfg, log),
                     fix_label="Take over", restart_audio=True)
    return Check("pw:sinks", "Virtual sinks (MAIN / AUX buses)", "fail", f"missing: {', '.join(missing)}",
                 fix=lambda log: _fix_sinks(cfg, log),
                 fix_label="Create", restart_audio=True)


def check_eq(cfg: dict, live: set[str]) -> Check:
    from audio_eq import CHAINS, DEFAULTS, eq_sink, render_conf
    nodes = cfg.get("nodes", {})
    buses = [b for b in (nodes.get("main"), nodes.get("aux")) if b in CHAINS]
    missing = [eq_sink(b) for b in buses if eq_sink(b) not in live]
    if not missing and EQ_CONF.exists():
        return Check("pw:eq", "EQ sinks in front of each bus", "ok", ", ".join(eq_sink(b) for b in buses))

    def fix(log: Log):
        if EQ_CONF.exists():
            log(f"{EQ_CONF.name} exists — keeping your EQ values")
        else:
            _write(EQ_CONF, render_conf([(b, DEFAULTS) for b in buses]), log)
    return Check("pw:eq", "EQ sinks in front of each bus", "fail",
                 f"missing: {', '.join(missing)}" if missing else f"{EQ_CONF.name} missing",
                 fix=fix, fix_label="Create", restart_audio=True)


def check_clock_conf(cfg: dict) -> Check:
    if CLOCK_CONF.exists() and PULSE_CONF.exists():
        return Check("pw:clock", "Audio format config (sample rate, buffer, resampler)", "ok",
                     f"{CLOCK_CONF.name}, {PULSE_CONF.name}")

    def fix(log: Log):
        audio = effective_audio(cfg)
        _write(CLOCK_CONF, render_clock(audio), log)
        _write(PULSE_CONF, render_clock(audio, pulse=True), log)
    return Check("pw:clock", "Audio format config (sample rate, buffer, resampler)", "warn",
                 "not managed yet — PipeWire defaults / hand-written files in use. Creating it "
                 "adopts your current live values.", fix=fix, fix_label="Create", restart_audio=True)


def check_devices(cfg: dict) -> Check:
    nodes = cfg.get("nodes", {})
    sinks = {s["name"] for s in pactl_json("sinks")}
    sources = {s["name"] for s in pactl_json("sources")}
    want = {"headphones": sinks, "speakers": sinks, "mic": sources}
    missing = [f"{role} ({nodes.get(role) or 'not set'})" for role, pool in want.items()
               if nodes.get(role) not in pool]
    if not missing:
        return Check("devices", "Audio devices assigned (headphones, speakers, mic)", "ok",
                     "all connected")
    return Check("devices", "Audio devices assigned (headphones, speakers, mic)",
                 "fail" if len(missing) == len(want) else "warn",
                 "not found: " + "; ".join(missing) + " — pick yours in Audio Nodes",
                 gui_action="open:nodes", fix_label="Choose…")


# ── service + launchers ───────────────────────────────────────────────────────

def render_unit() -> str:
    return f"""\
[Unit]
Description=MIDI Audio Control Daemon (Python)
After=pipewire.service pipewire-pulse.service wireplumber.service
Wants=pipewire.service

[Service]
Type=simple
ExecStart={VENV_PYTHON} {APP_DIR / 'midi-control-daemon.py'}
WorkingDirectory={APP_DIR}
Restart=always
RestartSec=2

Environment=XDG_RUNTIME_DIR=%t
Environment=DISPLAY=%E{{DISPLAY}}

[Install]
WantedBy=default.target
"""


def check_service() -> Check:
    title = "Background daemon service (midi-control-daemon)"
    if not UNIT_FILE.exists():
        return Check("svc:daemon", title, "fail", "not installed", fix=_fix_service, fix_label="Install")
    text = UNIT_FILE.read_text()
    if str(APP_DIR / "midi-control-daemon.py") not in text.replace("%h", str(HOME)):
        return Check("svc:daemon", title, "fail", f"points somewhere else, not {APP_DIR}",
                     fix=_fix_service, fix_label="Repoint")
    enabled = sh("systemctl", "--user", "is-enabled", UNIT_NAME).stdout.strip()
    active = sh("systemctl", "--user", "is-active", UNIT_NAME).stdout.strip()
    if enabled != "enabled":
        return Check("svc:daemon", title, "warn", f"installed but {enabled or 'not enabled'} at login",
                     fix=_fix_service, fix_label="Enable")
    return Check("svc:daemon", title, "ok" if active == "active" else "warn",
                 f"enabled, {active}")


def _fix_service(log: Log) -> None:
    _write(UNIT_FILE, render_unit(), log)
    for args in (("daemon-reload",), ("enable", "--now", UNIT_NAME)):
        r = sh("systemctl", "--user", *args, timeout=30)
        log(f"$ systemctl --user {' '.join(args)} {r.stderr.strip()}".rstrip())


LAUNCHERS = {
    "midi-control.desktop": ("MIDI Control Panel", "Mixer, EQ and macropad audio routing",
                             "midi-control-gui.py", "audio-midi", "AudioVideo;Audio;Midi;"),
    "virt-eq.desktop":      ("Virtual Output EQ", "Live EQ for the MAIN / AUX buses",
                             "virt-eq-gui.py", "audio-x-generic", "AudioVideo;Audio;Mixer;"),
}


def check_launchers() -> Check:
    bad = []
    for fname, (_, _, script, _, _) in LAUNCHERS.items():
        p = APPS_DIR / fname
        if not p.exists() or str(APP_DIR / script) not in p.read_text():
            bad.append(fname)
    if not bad:
        return Check("launchers", "App-menu launchers", "ok", ", ".join(LAUNCHERS))

    def fix(log: Log):
        for fname, (name, comment, script, icon, cats) in LAUNCHERS.items():
            _write(APPS_DIR / fname, f"""\
[Desktop Entry]
Type=Application
Name={name}
Comment={comment}
Exec=/usr/bin/env python3 {APP_DIR / script}
Icon={icon}
Terminal=false
Categories={cats}
Keywords=midi;audio;pipewire;mixer;eq;
""", log)
    return Check("launchers", "App-menu launchers", "warn", f"missing or outdated: {', '.join(bad)}",
                 fix=fix, fix_label="Install")


# ── audio settings ────────────────────────────────────────────────────────────

def audio_settings_from_live() -> dict:
    """Adopt the running PipeWire clock settings so taking over changes nothing."""
    s = pw_settings()
    audio = {**DEFAULT_AUDIO, "devices": {}}
    try:
        audio["sample_rate"] = int(s.get("clock.rate", audio["sample_rate"]))
        audio["quantum"] = int(s.get("clock.quantum", audio["quantum"]))
        audio["min_quantum"] = int(s.get("clock.min-quantum", audio["min_quantum"]))
        audio["max_quantum"] = int(s.get("clock.max-quantum", audio["max_quantum"]))
        rates = [int(x) for x in re.findall(r"\d+", s.get("clock.allowed-rates", ""))]
        audio["adaptive_rate"] = len(rates) > 1
    except ValueError:
        pass
    return audio


# ── running everything ────────────────────────────────────────────────────────

def run_checks(cfg: dict) -> list[Check]:
    live = live_node_names()
    return [
        *check_tools(),
        check_audio_services(),
        check_pulse_server(),
        check_venv(),
        check_input_access(cfg),
        check_config_file(),
        check_conflicts(cfg),
        check_virtual_sinks(cfg, live),
        check_eq(cfg, live),
        check_clock_conf(cfg),
        check_devices(cfg),
        check_service(),
        check_launchers(),
    ]


def _write(path: Path, text: str, log: Log) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists() and path.read_text() != text:
        backup = BACKUP_DIR / "replaced" / time.strftime("%Y%m%d-%H%M%S") / path.name
        backup.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup)
        log(f"backed up old {path.name} → {backup}")
    path.write_text(text)
    log(f"wrote {path}")


def _root(cmd: list[str], log: Log) -> None:
    """Run a command as root through polkit (graphical password prompt)."""
    if not have("pkexec"):
        raise RuntimeError("pkexec not found — run as root yourself:\n  sudo " + " ".join(cmd))
    log("$ pkexec " + " ".join(cmd))
    p = subprocess.Popen(["pkexec", *cmd], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    for line in p.stdout:
        log(line.rstrip())
    if p.wait():
        raise RuntimeError(f"{cmd[0]} failed ({p.returncode}) — password dialog cancelled?")


def restart_audio_stack(log: Log, buses: list[str]) -> None:
    """Restart PipeWire + WirePlumber, wait for the buses, then the daemon."""
    log("$ systemctl --user restart pipewire pipewire-pulse wireplumber")
    sh("systemctl", "--user", "restart", "pipewire.service", "pipewire-pulse.service",
       "wireplumber.service", timeout=30)
    deadline = time.time() + 15
    while time.time() < deadline:
        if all(b in live_node_names() for b in buses if b):
            break
        time.sleep(0.5)
    else:
        log("⚠ buses did not come back within 15 s — check the Setup tab")
    if sh("systemctl", "--user", "is-enabled", UNIT_NAME).stdout.strip() == "enabled":
        sh("systemctl", "--user", "restart", UNIT_NAME, timeout=30)
        log(f"restarted {UNIT_NAME} (re-links outputs)")


def run_fixes(checks: list[Check], cfg: dict, log: Log) -> bool:
    """Run every fixable check's fix. Returns True if all steps succeeded."""
    todo = [c for c in checks if c.fixable]
    ok = True
    pkgs = sorted({p for c in todo for p in c.packages})
    if pkgs:
        cmd = install_command(pkgs)
        if cmd:
            try:
                _root(cmd, log)
            except RuntimeError as e:
                log(f"✗ {e}")
                ok = False
        else:
            log("✗ unknown package manager — install manually: " + ", ".join(pkgs))
            ok = False
    restart = False
    for c in todo:
        if not c.fix:
            continue
        log(f"── {c.title}")
        try:
            c.fix(log)
            restart |= c.restart_audio
        except Exception as e:      # keep going; report at the end
            log(f"✗ {e}")
            ok = False
    if restart:
        nodes = cfg.get("nodes", {})
        restart_audio_stack(log, [nodes.get("main"), nodes.get("aux")])
    return ok
