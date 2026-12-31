"""Virtual microphone: your real mic plus the apps you pick, as one input.

    picked apps ──► virt_mic_apps (level) ──► virt_mic ──► Discord, OBS, games…
    real mic ───────────────────────────────►

The GUI only edits the pick list (SELECTION_PATH); the daemon runs MicRouter,
which creates the two nodes and keeps the links matching that list. Apps stay
on their MAIN / AUX bus — the mic gets an extra copy.
"""

import json
import os
import select
import subprocess
import sys
import time
from pathlib import Path

MIC_NODE  = "virt_mic"          # what other programs record from
APPS_NODE = "virt_mic_apps"     # sub-mix of the picked apps, own volume
SELECTION_PATH = Path.home() / ".config/midi-control/mic-apps.json"

_NODES = (
    (APPS_NODE, "Apps to Mic", "Audio/Sink"),
    (MIC_NODE, "Virtual Mic (Mic + Apps)", "Audio/Source/Virtual"),
)
LINK_TAG = "midi-control.mic"
# output channel → virtual mic channels (LFE is dropped)
_CHANNELS = {
    "FL": ("FL",), "FR": ("FR",), "RL": ("FL",), "RR": ("FR",),
    "SL": ("FL",), "SR": ("FR",), "FC": ("FL", "FR"), "MONO": ("FL", "FR"),
    "AUX0": ("FL",), "AUX1": ("FR",),
}


# ── selection (shared by GUI and daemon) ──────────────────────────────────────

def app_key(props: dict) -> str:
    """Stable name for an app stream, the same in pactl and pw-dump output."""
    return props.get("application.name") or props.get("node.name") or ""


def load_selection() -> list[str]:
    try:
        return [str(a) for a in json.loads(SELECTION_PATH.read_text())["apps"]]
    except (OSError, ValueError, KeyError, TypeError):
        return []


def set_app_selected(name: str, on: bool) -> None:
    apps = [a for a in load_selection() if a != name] + ([name] if on else [])
    SELECTION_PATH.parent.mkdir(parents=True, exist_ok=True)
    tmp = SELECTION_PATH.with_suffix(".tmp")
    tmp.write_text(json.dumps({"apps": apps}, indent=2))
    os.replace(tmp, SELECTION_PATH)


# ── graph logic (pure) ────────────────────────────────────────────────────────

class Graph:
    """The parts of a pw-dump that matter here."""

    def __init__(self, dump: list):
        self.nodes: dict[int, dict] = {}
        self.ports: dict[int, list[tuple[int, str, str]]] = {}
        self.links: dict[tuple[int, int], int] = {}
        self.ours: set[int] = set()        # ids of links MicRouter made
        clients = {}
        link_infos = []
        for o in dump:
            info = o.get("info") or {}
            props = info.get("props") or {}
            kind = o.get("type", "").rsplit(":", 1)[-1]
            if kind == "Client":
                clients[o["id"]] = props
            elif kind == "Node":
                self.nodes[o["id"]] = props
            elif kind == "Port":
                self.ports.setdefault(props.get("node.id"), []).append(
                    (o["id"], info.get("direction", ""), props.get("audio.channel", "")))
            elif kind == "Link":
                link_infos.append((o["id"], info))
        for lid, info in link_infos:
            self.links[(info.get("output-port-id"), info.get("input-port-id"))] = lid
            if LINK_TAG in (info.get("props") or {}):
                self.ours.add(lid)
        for props in self.nodes.values():
            if not props.get("application.name"):
                name = clients.get(props.get("client.id"), {}).get("application.name")
                if name and props.get("media.class") == "Stream/Output/Audio" \
                        and props.get("client.api") == "pipewire-pulse":
                    props["application.name"] = name

    def find(self, name: str) -> int | None:
        return next((i for i, p in self.nodes.items() if p.get("node.name") == name), None)

    def pairs(self, src: int, dst: int) -> set[tuple[int, int]]:
        ins = {ch: pid for pid, d, ch in self.ports.get(dst, []) if d == "input"}
        return {(pid, ins[t])
                for pid, d, ch in self.ports.get(src, []) if d == "output"
                for t in _CHANNELS.get(ch, ()) if t in ins}


def plan(g: Graph, mic: str, apps: list[str]) -> tuple[set, set]:
    """(port pairs to link, link ids to remove) for the two virtual nodes.

    Only links carrying LINK_TAG are ever removed; anything made by hand or by
    WirePlumber is left alone.
    """
    apps_id, mic_id = g.find(APPS_NODE), g.find(MIC_NODE)
    if apps_id is None or mic_id is None:
        return set(), set()
    want = g.pairs(apps_id, mic_id)
    hw = g.find(mic) if mic and mic != MIC_NODE else None
    if hw is not None:
        want |= g.pairs(hw, mic_id)

    for nid, props in g.nodes.items():
        if props.get("media.class") == "Stream/Output/Audio" \
                and not props.get("node.name", "").startswith("virt_") \
                and app_key(props) in apps:
            want |= g.pairs(nid, apps_id)
    stale = {lid for pair, lid in g.links.items() if lid in g.ours and pair not in want}
    return want - set(g.links), stale


# ── daemon side ───────────────────────────────────────────────────────────────

def _sh(*cmd: str) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, capture_output=True, text=True, timeout=5)


def _create(name: str, desc: str, media_class: str) -> None:
    _sh("pw-cli", "create-node", "adapter",
        f'{{ factory.name=support.null-audio-sink node.name={name}'
        f' node.description="{desc}" media.class={media_class}'
        ' audio.position=[FL FR] audio.rate=48000'
        ' monitor.channel-volumes=true monitor.passthrough=true'
        # low priority: never picked as the default device by itself
        ' priority.session=10 priority.driver=10 object.linger=true'
        # let the hardware mic sleep while nobody records the virtual one
        ' node.passive=true }')


def _dump() -> Graph:
    return Graph(json.loads(_sh("pw-dump").stdout or "[]"))


class MicRouter:
    def __init__(self, get_mic):
        self._get_mic = get_mic            # callable → hardware mic node name

    def sync(self) -> None:
        g = _dump()
        if not g.nodes:
            return                         # PipeWire is down
        missing = [n for n in _NODES if g.find(n[0]) is None]
        if missing:
            for n in missing:
                _create(*n)
            time.sleep(0.3)
            g = _dump()
        add, remove = plan(g, self._get_mic(), load_selection())
        for lid in remove:
            _sh("pw-link", "-d", str(lid))
        for o, i in add:
            # passive, like the nodes: never keeps a mic or app awake by itself
            _sh("pw-link", "-P", "-p", f'{{ "{LINK_TAG}": "true" }}', str(o), str(i))

    @staticmethod
    def _stamp():
        try:
            return SELECTION_PATH.stat().st_mtime_ns
        except OSError:
            return None

    def run(self) -> None:
        """Re-sync whenever streams/devices come or go or the pick list changes."""
        while True:
            proc = None
            try:
                proc = subprocess.Popen(["pactl", "subscribe"], stdout=subprocess.PIPE,
                                        stderr=subprocess.DEVNULL)
                fd = proc.stdout.fileno()
                seen: object = ()          # differs from any stamp → sync at once
                buf, dirty = b"", False
                while True:
                    now = (self._stamp(), self._get_mic())
                    if dirty or now != seen:
                        seen, dirty = now, False
                        self.sync()
                    if not select.select([fd], [], [], 0.3)[0]:
                        continue
                    data = os.read(fd, 65536)
                    if not data:
                        break              # PipeWire restarted
                    buf += data
                    *lines, buf = buf.split(b"\n")
                    # "change" on a sink-input covers an app being moved; plain
                    # device volume changes are ignored
                    dirty = any(b"sink-input" in l or
                                ((b"'new'" in l or b"'remove'" in l) and
                                 (b" on source #" in l or b" on sink #" in l))
                                for l in lines)
            except Exception as e:
                print(f"[MIC] {e} — retrying", file=sys.stderr, flush=True)
            finally:
                if proc:
                    proc.kill()
                    proc.wait()
            time.sleep(2)
