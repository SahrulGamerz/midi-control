"""Live spectrum of a bus's output, drawn behind the EQ curve (audio_eq.Curve).

Captures the bus null sink's monitor (i.e. the audio *after* the EQ) with
parec, only while running. numpy is used for the FFT when installed; otherwise
a pure-Python FFT with a shorter window.
"""
import cmath
import math
from array import array

from PyQt6.QtCore import QObject, QProcess, QTimer, pyqtSignal

try:
    import numpy as np
except ImportError:
    np = None

RATE = 48000
N = 8192 if np else 2048
FRAME_MS = 33
FMIN, FMAX, POINTS = 20, 20000, 180
FLOOR_DB = -120.0
FALL_DB = 1.6                  # max drop per frame, so peaks fall smoothly
TILT = 3.0                     # dB/octave around 1 kHz; music then looks level
CLIENT = "midi-mixer-meter"    # same name as the mixer's meters

FREQS = [FMIN * (FMAX / FMIN) ** (i / (POINTS - 1)) for i in range(POINTS)]
_TILT = [TILT * math.log2(f / 1000) for f in FREQS]
_WINDOW = [0.5 - 0.5 * math.cos(2 * math.pi * i / N) for i in range(N)]


def _fft(x):
    n = len(x)
    if n == 1:
        return x
    even, odd = _fft(x[::2]), _fft(x[1::2])
    odd = [cmath.exp(-2j * math.pi * k / n) * o for k, o in enumerate(odd)]
    return [e + o for e, o in zip(even, odd)] + [e - o for e, o in zip(even, odd)]


def _amplitudes(samples):
    """Bin amplitudes; a full-scale sine reads 1.0."""
    if np:
        spec = np.abs(np.fft.rfft(np.asarray(samples) * np.asarray(_WINDOW)))
        return (spec * (4 / N)).tolist()
    spec = _fft([s * w for s, w in zip(samples, _WINDOW)])
    return [abs(c) * 4 / N for c in spec[:N // 2 + 1]]


def analyze(samples):
    """N mono samples -> tilted level in dB at each of FREQS."""
    amp = _amplitudes(samples)
    half = (FMAX / FMIN) ** (0.5 / (POINTS - 1))    # half a point's width
    out = []
    for f in FREQS:
        lo, hi = f / half * N / RATE, f * half * N / RATE
        if hi - lo < 1:                             # bass: between two bins
            pos = f * N / RATE
            i = int(pos)
            a = amp[i] + (amp[i + 1] - amp[i]) * (pos - i)
        else:
            a = max(amp[math.ceil(lo):int(hi) + 1])
        out.append(a)
    # light smoothing across neighbours, less jagged
    smooth = [(a + 2 * b + c) / 4 for a, b, c in zip(out[:1] + out, out, out[1:] + out[-1:])]
    return [max(20 * math.log10(max(a, 1e-12)) + tilt, FLOOR_DB)
            for a, tilt in zip(smooth, _TILT)]


class Spectrum(QObject):
    """Emits frame(levels), one dB value per FREQS entry, while running."""
    frame = pyqtSignal(list)

    def __init__(self, sink: str, parent=None):
        super().__init__(parent)
        self._sink = sink
        self._running = False
        self._buf = bytearray()
        self._idle = 0                 # frames since audio last arrived
        self._proc = QProcess(self)
        self._proc.readyReadStandardOutput.connect(self._read)
        # parec exits when PipeWire restarts or the sink is missing; try again
        self._retry = QTimer(self, singleShot=True, interval=2000, timeout=self._launch)
        self._proc.finished.connect(lambda *_: self._running and self._retry.start())
        self._timer = QTimer(self, interval=FRAME_MS, timeout=self._tick)

    def start(self):
        if not self._running:
            self._running = True
            self._launch()
            self._timer.start()

    def stop(self):
        self._running = False
        self._timer.stop()
        self._retry.stop()
        if self._proc.state() != QProcess.ProcessState.NotRunning:
            self._proc.kill()
            self._proc.waitForFinished(500)

    def _launch(self):
        self._buf = bytearray(4 * N)
        self._proc.start("parec", [
            "--raw", "--format=float32le", "--channels=1", f"--rate={RATE}",
            "--latency-msec=20", f"--client-name={CLIENT}",
            "--property=node.dont-reconnect=true", "-d", f"{self._sink}.monitor"])

    def _read(self):
        self._buf += bytes(self._proc.readAllStandardOutput())
        self._idle = 0

    def _tick(self):
        self._idle += 1
        if self._idle == 1:
            end = len(self._buf) - len(self._buf) % 4       # whole samples only
            del self._buf[:end - 4 * N]
            self.frame.emit(analyze(array("f", bytes(self._buf[:4 * N]))))
        elif self._idle > 10:                               # stalled: fall away
            self.frame.emit([FLOOR_DB] * POINTS)
