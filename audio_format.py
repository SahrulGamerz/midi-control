"""Audio format settings + live "where is quality lost?" analysis.

probe_devices()   what each output/input can really do (ALSA /proc, pw-dump)
resolve_device()  turn an Audio-tab choice ("auto" / explicit) into rate+format
analyze()         findings for the live graph: resampling, bit-depth
                  reduction, dropouts (xruns), EQ clipping, pending changes

Severity: "loss" (red: audible or measurable quality loss / dropouts),
"warn" (yellow: not applied / risky), "info" (resampled up, no loss), "ok".
"""
from __future__ import annotations

import math
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path

import setup_check as sc

# SPA format name -> (bits, ALSA name as listed in /proc/asound)
FORMATS = {
    "S16LE":    (16, "S16_LE"),
    "S24LE":    (24, "S24_3LE"),
    "S24_32LE": (24, "S24_LE"),
    "S32LE":    (32, "S32_LE"),
    "F32LE":    (32, "FLOAT_LE"),
}
_ALSA_TO_SPA = {alsa: spa for spa, (_, alsa) in FORMATS.items()}
_BITS_TO_SPA = {16: "S16LE", 24: "S24LE", 32: "S32LE"}


def bits_of(fmt: str) -> int:
    f = fmt.upper().replace("_", "")
    if f.startswith("FLOAT32") or f.startswith("F32"):
        return 32
    m = re.search(r"(\d+)", f)
    return int(m.group(1)) if m else 0


def bitrate_kbps(rate: int, bits: int, channels: int = 2) -> float:
    return rate * bits * channels / 1000


def latency_ms(quantum: int, rate: int) -> float:
    return quantum / rate * 1000 if rate else 0


# ── device capabilities ───────────────────────────────────────────────────────

@dataclass
class Device:
    role: str
    node: str
    description: str = ""
    kind: str = "sink"                 # sink | source
    present: bool = False
    rates: list[int] = field(default_factory=list)     # supported
    formats: list[str] = field(default_factory=list)   # supported, SPA names
    cur_rate: int = 0
    cur_format: str = ""
    caps_source: str = ""              # where the capability list came from


def _parse_usb_stream(text: str, playback: bool) -> tuple[list[int], list[str]]:
    section = "Playback:" if playback else "Capture:"
    if section not in text:
        return [], []
    body = text.split(section, 1)[1]
    other = "Capture:" if playback else "Playback:"
    body = body.split(other, 1)[0]
    rates, fmts = set(), set()
    for fmt, rates_s in re.findall(r"Format: (\S+)\s+(?:.*\n)*?\s*Rates: ([^\n]+)", body):
        spa = _ALSA_TO_SPA.get(fmt)
        if spa:
            fmts.add(spa)
        rates.update(int(r) for r in re.findall(r"\d+", rates_s))
    return sorted(rates), sorted(fmts, key=bits_of)


def _parse_hda_codec(text: str) -> tuple[list[int], list[str]]:
    rates = re.search(r"rates \[0x[0-9a-f]+\]: ([\d ]+)", text)
    bits = re.search(r"bits \[0x[0-9a-f]+\]: ([\d ]+)", text)
    r = sorted(int(x) for x in rates.group(1).split()) if rates else []
    b = sorted({int(x) for x in bits.group(1).split()}) if bits else []
    return r, [_BITS_TO_SPA[x] for x in b if x in _BITS_TO_SPA]


def _caps_for_card(card: str, playback: bool) -> tuple[list[int], list[str], str]:
    base = Path(f"/proc/asound/card{card}")
    for stream in sorted(base.glob("stream*")):
        rates, fmts = _parse_usb_stream(stream.read_text(errors="replace"), playback)
        if rates:
            return rates, fmts, f"ALSA {stream.name}"
    codec = base / "codec#0"
    if codec.exists():
        rates, fmts = _parse_hda_codec(codec.read_text(errors="replace"))
        if rates:
            return rates, fmts, "ALSA codec (approx.)"
    return [], [], ""


def _spec(spec: str) -> tuple[str, int]:
    """'s32le 2ch 192000Hz' -> ('S32LE', 192000)."""
    m = re.match(r"(\S+) \d+ch (\d+)Hz", spec or "")
    if not m:
        return "", 0
    fmt = m.group(1).upper().replace("FLOAT32LE", "F32LE")
    return fmt, int(m.group(2))


def probe_devices(cfg: dict) -> dict[str, Device]:
    nodes = cfg.get("nodes", {})
    sinks = {s["name"]: s for s in sc.pactl_json("sinks")}
    sources = {s["name"]: s for s in sc.pactl_json("sources")}
    out = {}
    for role, kind in (("headphones", "sink"), ("speakers", "sink"), ("mic", "source")):
        name = nodes.get(role, "")
        entry = (sinks if kind == "sink" else sources).get(name)
        d = Device(role, name, kind=kind, present=entry is not None)
        if entry:
            d.description = entry.get("description", name)
            d.cur_format, d.cur_rate = _spec(entry.get("sample_specification", ""))
            card = entry.get("properties", {}).get("alsa.card")
            if card is not None:
                d.rates, d.formats, d.caps_source = _caps_for_card(str(card), kind == "sink")
            if not d.rates and d.cur_rate:
                d.rates, d.formats, d.caps_source = [d.cur_rate], [d.cur_format], "current format only"
        out[role] = d
    return out


def resolve_device(dev: Device, choice: dict, bus_rate: int) -> tuple[int, str]:
    """Rate + SPA format the device rule should use.

    auto rate   = the bus rate if supported, else the highest supported rate
                  (fewest lost frequencies), else the bus rate.
    auto format = deepest supported integer format.
    """
    rate = choice.get("rate", "auto")
    if rate == "auto":
        rate = bus_rate if (not dev.rates or bus_rate in dev.rates) else max(dev.rates)
    fmt = choice.get("format", "auto")
    if fmt == "auto":
        ints = [f for f in dev.formats if not f.startswith("F")]
        fmt = max(ints, key=bits_of) if ints else (dev.formats[-1] if dev.formats else "S32LE")
    return int(rate), fmt


# ── dropouts (xruns) ──────────────────────────────────────────────────────────

def xrun_counts() -> dict[str, int]:
    """Cumulative ERR (xrun) count per node from `pw-top -b`."""
    try:
        out = subprocess.run(["pw-top", "-b", "-n", "2"], capture_output=True, text=True,
                             timeout=6).stdout
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return {}
    counts: dict[str, int] = {}
    for line in out.splitlines():
        # S ID QUANT RATE WAIT BUSY W/Q B/Q ERR [FORMAT…] NAME
        m = re.match(r"^\s*[RIS]\s+\d+\s+\d+\s+\d+\s+\S+\s+\S+\s+\S+\s+\S+\s+(\d+)\s+(.*)$", line)
        if m:
            name = m.group(2).split()[-1]
            counts[name] = int(m.group(1))       # last sample wins (latest totals)
    return counts


# ── analysis ──────────────────────────────────────────────────────────────────

@dataclass
class Finding:
    severity: str          # loss | warn | info | ok
    where: str
    message: str
    hint: str = ""


def _eq_peak_db(node_name: str, dump: list) -> float | None:
    """Highest point of an EQ chain's response incl. preamp (dB)."""
    from audio_eq import BANDS, biquad, find_node, mag_db
    nid, vals = find_node(dump, node_name)
    if nid is None:
        return None
    pre = vals.get("pre:Gain", 0.0)
    coeffs = [biquad(kind, vals.get(f"{n}:Freq", 1000), vals.get(f"{n}:Q", 1.0),
                     vals.get(f"{n}:Gain", 0.0)) for n, kind, _ in BANDS]
    peak = -99.0
    for i in range(160):
        f = 20 * (1000 ** (i / 159))
        peak = max(peak, pre + sum(mag_db(c, f) for c in coeffs))
    return peak


def analyze(cfg: dict, devices: dict[str, Device], xruns_now: dict[str, int],
            xruns_before: dict[str, int], interval_s: float, aux_target: str) -> list[Finding]:
    from audio_eq import CHAINS, eq_sink, pw_dump
    audio = {**sc.DEFAULT_AUDIO, **cfg.get("audio", {})}
    nodes = cfg.get("nodes", {})
    sinks = {s["name"]: s for s in sc.pactl_json("sinks")}
    live = sc.pw_settings()
    F: list[Finding] = []

    # clock / pending config
    want_rate = audio["sample_rate"]
    live_rate = int(live.get("clock.rate", 0) or 0)
    if live_rate and live_rate != want_rate:
        F.append(Finding("warn", "Clock", f"Running at {live_rate} Hz, Audio tab says {want_rate} Hz",
                         "Apply & restart PipeWire to use the new rate"))
    q, live_q = audio["quantum"], int(live.get("clock.quantum", 0) or 0)
    if live_q and live_q != q:
        F.append(Finding("warn", "Clock", f"Buffer is {live_q} samples, Audio tab says {q}",
                         "Apply & restart PipeWire"))
    lat = latency_ms(q, want_rate)
    if lat < 2.7:
        F.append(Finding("warn", "Clock", f"Very small buffer ({q} samples = {lat:.1f} ms)",
                         "Risk of dropouts on a busy system"))
    elif lat > 60:
        F.append(Finding("info", "Clock", f"Large buffer ({q} samples = {lat:.0f} ms latency)",
                         "Fine for music; noticeable delay for games/calls"))
    if audio["resample_quality"] < 4:
        F.append(Finding("warn", "Resampler", f"Low resample quality ({audio['resample_quality']})",
                         "Audible artefacts when rates differ; 4 is PipeWire's default, 10 is high"))

    # buses + what they feed
    feeds = {nodes.get("main"): ["headphones"],
             nodes.get("aux"): [aux_target] if aux_target in ("headphones", "speakers") else []}
    for bus, roles in feeds.items():
        if not bus:
            continue
        b = sinks.get(bus)
        if not b:
            F.append(Finding("loss", bus, "Bus is missing — nothing plays through it", "Run Setup"))
            continue
        _, bus_rate = _spec(b.get("sample_specification", ""))
        if bus_rate and bus_rate != want_rate and sc.SINKS_CONF.exists():
            F.append(Finding("warn", bus, f"Bus runs at {bus_rate} Hz, Audio tab says {want_rate} Hz",
                             "Apply & restart PipeWire"))
        for role in roles:
            d = devices.get(role)
            if not d or not d.present:
                F.append(Finding("loss", role.capitalize(), f"{nodes.get(role) or 'not set'} not connected",
                                 "Plug it in or pick another device in Audio Nodes"))
                continue
            where = f"{bus} → {role}"
            if d.cur_rate and bus_rate:
                if d.cur_rate < bus_rate:
                    lost_khz = d.cur_rate / 2000
                    audible = " (above hearing range)" if d.cur_rate >= 44100 else " — AUDIBLE"
                    F.append(Finding("loss", where,
                                     f"Downsampled {bus_rate / 1000:g} → {d.cur_rate / 1000:g} kHz: content "
                                     f"above {lost_khz:g} kHz is removed{audible}",
                                     f"Max supported by {d.description}: {max(d.rates or [d.cur_rate]) / 1000:g} kHz"
                                     " — lower the sample rate to match, or accept it"))
                elif d.cur_rate > bus_rate:
                    F.append(Finding("info", where, f"Upsampled {bus_rate / 1000:g} → {d.cur_rate / 1000:g} kHz "
                                                    "(no loss, costs some CPU)"))
                else:
                    F.append(Finding("ok", where, f"Bit-perfect rate ({d.cur_rate / 1000:g} kHz)"))
            bits = bits_of(d.cur_format)
            if bits and bits < 24:
                best = max((bits_of(f) for f in d.formats), default=bits)
                F.append(Finding("loss", where,
                                 f"{bits}-bit output: the 32-bit float mix is truncated to {bits}-bit "
                                 f"({bits * 6} dB dynamic range)",
                                 "Device only supports 16-bit" if best <= 16
                                 else f"Device supports {best}-bit — choose it below"))
            want_r, want_f = resolve_device(d, audio["devices"].get(role, {}), want_rate)
            if (d.cur_rate, d.cur_format) != (want_r, want_f) and sc.DEV_CONF.exists():
                F.append(Finding("warn", role.capitalize(),
                                 f"Running {d.cur_format} {d.cur_rate} Hz, Audio tab wants {want_f} {want_r} Hz",
                                 "Apply & restart PipeWire (or the device refused it)"))
            if d.rates and want_r not in d.rates:
                F.append(Finding("loss", role.capitalize(), f"{want_r} Hz is not supported by this device",
                                 f"Supported: {', '.join(str(r) for r in d.rates)}"))

    # apps entering the buses at another rate
    for si in sc.pactl_json("sink-inputs"):
        props = si.get("properties", {})
        name = props.get("node.name", "")
        if name.endswith("_eq.out") or name.startswith("virt_"):
            continue
        fmt, rate = _spec(si.get("sample_specification", ""))
        app = props.get("application.name") or name
        if rate and want_rate and rate != want_rate:
            F.append(Finding("info", app, f"Plays {rate / 1000:g} kHz → converted to {want_rate / 1000:g} kHz bus",
                             "Upsampling adds no loss" if rate < want_rate else
                             "Source is higher-res than the bus — raise the sample rate to keep it"))

    # dropouts
    if xruns_before:
        friendly = {s["name"]: s.get("description") or s["name"] for s in sinks.values()}
        friendly.update({s["name"]: s.get("description") or s["name"] for s in sc.pactl_json("sources")})
        for name, n in sorted(xruns_now.items()):
            delta = n - xruns_before.get(name, n)
            if delta > 0:
                F.append(Finding("loss", friendly.get(name, name),
                                 f"{delta} dropout(s) in the last {interval_s:.0f} s (clicks/gaps)",
                                 "Raise the buffer (quantum) or min-quantum"))

    # EQ clipping
    try:
        dump = pw_dump()
    except Exception:
        dump = []
    for bus in (nodes.get("main"), nodes.get("aux")):
        if bus not in CHAINS:
            continue
        peak = _eq_peak_db(eq_sink(bus), dump)
        if peak is not None and peak > 0.05:
            F.append(Finding("loss", f"EQ {bus}", f"EQ boosts up to {peak:+.1f} dB → loud audio clips",
                             f"Lower its preamp by {peak:.1f} dB"))

    # hand-written files that silently beat the Audio tab
    for c in sc.find_conflicts(cfg):
        if c.severity == "fail":
            F.append(Finding("loss", c.path.name, c.reason, "Setup tab → Move to backup"))

    if not any(f.severity in ("loss", "warn") for f in F):
        F.insert(0, Finding("ok", "Overall", "No quality loss detected"))
    # merge identical rows (e.g. several Firefox tabs)
    merged: dict[tuple, list] = {}
    for f in F:
        merged.setdefault((f.severity, f.where, f.message, f.hint), []).append(f)
    F = [Finding(sev, f"{where} ×{len(v)}" if len(v) > 1 else where, msg, hint)
         for (sev, where, msg, hint), v in merged.items()]
    order = {"loss": 0, "warn": 1, "info": 2, "ok": 3}
    return sorted(F, key=lambda f: order[f.severity])


def write_audio_config(cfg: dict, devices: dict[str, Device], log) -> None:
    """Write clock + pulse + virtual sink + device-format configs from cfg."""
    audio = sc.effective_audio(cfg)
    sc._write(sc.CLOCK_CONF, sc.render_clock(audio), log)
    sc._write(sc.PULSE_CONF, sc.render_clock(audio, pulse=True), log)
    sc._fix_sinks(cfg, log)          # moves a hand-written duplicate first
    rules = {}
    for role in ("headphones", "speakers"):
        d = devices.get(role)
        if d and d.present:
            rate, fmt = resolve_device(d, audio["devices"].get(role, {}), audio["sample_rate"])
            rules[d.node] = {"audio.rate": rate, "audio.format": fmt}
    sc._write(sc.DEV_CONF, sc.render_device_rules(rules), log)
