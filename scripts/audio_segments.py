"""Local-only VAD and bounded streaming segment metadata for the audio PoC.

No microphone, network, transcript persistence, or background capture is provided.
"""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path

import numpy as np

RATE = 16000
FRAME = 512
ROOT = Path(__file__).resolve().parents[1]


@dataclass(frozen=True)
class SegmentConfig:
    start_threshold: float = 0.5
    end_threshold: float = 0.35
    min_speech_frames: int = 5
    end_silence_frames: int = 20
    pre_roll_frames: int = 10
    tail_frames: int = 5
    max_segment_frames: int = 375  # 12 seconds

    def __post_init__(self):
        if not 0 < self.end_threshold <= self.start_threshold <= 1:
            raise ValueError("Invalid VAD probability thresholds")
        if self.min_speech_frames < 1 or self.end_silence_frames < 1:
            raise ValueError("Speech/silence lengths must be positive")
        if min(self.pre_roll_frames, self.tail_frames) < 0:
            raise ValueError("Padding must be nonnegative")
        if self.tail_frames > self.end_silence_frames or self.max_segment_frames <= self.pre_roll_frames + self.min_speech_frames:
            raise ValueError("Invalid padding or maximum segment length")


class EnergyDetector:
    """Fixed RMS baseline, deliberately not presented as a speech classifier."""
    def __init__(self, threshold=0.01):
        self.threshold = threshold

    def reset(self):
        pass

    def predict(self, frame):
        return float(np.sqrt(np.mean(frame * frame)) >= self.threshold)


class SileroDetector:
    def __init__(self, directory):
        import openvino as ov

        manifest = json.loads((ROOT / "models/manifests/silero-vad-openvino-16k.json").read_text(encoding="utf-8"))
        entry = manifest["files"][0]
        path = Path(directory) / entry["path"]
        if path.stat().st_size != entry["size_bytes"] or hashlib.sha256(path.read_bytes()).hexdigest() != entry["sha256"]:
            raise ValueError("VAD model size/hash mismatch")
        self.compiled = ov.Core().compile_model(path, "CPU", {
            "INFERENCE_PRECISION_HINT": "f32", "INFERENCE_NUM_THREADS": 1,
            "PERFORMANCE_HINT": "LATENCY"})
        self.request = self.compiled.create_infer_request()
        self.reset()

    def reset(self):
        self.state = np.zeros((2, 1, 128), np.float32)
        self.context = np.zeros((1, 64), np.float32)

    def predict(self, frame):
        if frame.shape != (FRAME,):
            raise ValueError("VAD requires 512 samples at 16 kHz")
        x = np.concatenate([self.context, frame[None]], axis=1)
        result = self.request.infer({"input": x, "state": self.state})
        self.state = result[self.compiled.output("stateN")].copy()
        self.context = x[:, -64:].copy()
        probability = float(result[self.compiled.output("output")][0, 0])
        if not np.isfinite(probability) or not 0 <= probability <= 1:
            raise ValueError("Invalid VAD output")
        return probability


class StreamingSegments:
    """Accept arbitrary PCM-float chunks, emit non-overlapping sample intervals.

    Only an incomplete frame and counters are retained, never full session audio.
    A caller must separately retain bounded audio until a segment is emitted.
    """
    def __init__(self, detector, config=None):
        self.detector = detector
        self.config = config or SegmentConfig()
        self.detector.reset()
        self.pending = np.empty(0, np.float32)
        self.cursor = 0
        self.last_end = 0
        self.sequence = 0
        self.closed = False
        self.start = None
        self.voiced = 0
        self.last_voice_end = 0
        self.continuation = False

    def _emit(self, end, reason):
        result = []
        if self.start is not None and (self.voiced >= self.config.min_speech_frames or (self.continuation and self.voiced > 0)):
            end = min(end, self.cursor)
            if end > self.start:
                self.sequence += 1
                result.append({"sequence": self.sequence, "start_sample": self.start,
                               "end_sample": end, "finalized_at_sample": self.cursor,
                               "reason": reason,
                               "follows_duration_split": self.continuation})
                self.last_end = end
        self.start = None
        self.voiced = 0
        self.continuation = False
        return result

    def _frame(self, frame, valid):
        probability = self.detector.predict(frame)
        if not np.isfinite(probability) or not 0 <= probability <= 1:
            raise ValueError("Invalid VAD score")
        frame_start = self.cursor
        self.cursor += valid
        threshold = self.config.start_threshold if self.start is None else self.config.end_threshold
        speech = probability >= threshold
        if self.start is None and speech:
            self.start = max(self.last_end, frame_start - self.config.pre_roll_frames * FRAME)
            self.voiced = 0
        if self.start is not None:
            if speech:
                self.voiced += 1
                self.last_voice_end = self.cursor
            elif self.cursor - self.last_voice_end >= self.config.end_silence_frames * FRAME:
                return self._emit(self.last_voice_end + self.config.tail_frames * FRAME, "silence")
            if self.cursor - self.start >= self.config.max_segment_frames * FRAME:
                # Bound long speech without audio overlap; repeated words remain legitimate.
                emitted = self._emit(self.cursor, "max_duration")
                self.start = self.cursor
                self.continuation = bool(emitted)
                return emitted
        return []

    def push(self, samples):
        if self.closed:
            raise ValueError("Stream is closed; create a fresh session")
        samples = np.asarray(samples, dtype=np.float32)
        if samples.ndim != 1 or not np.isfinite(samples).all() or (np.abs(samples) > 1).any():
            raise ValueError("Expected finite mono normalized audio")
        # A single transport chunk is bounded as well (up to one second).
        if len(samples) > RATE:
            raise ValueError("Input chunk exceeds one second")
        self.pending = np.concatenate([self.pending, samples])
        emitted = []
        while len(self.pending) >= FRAME:
            frame = self.pending[:FRAME]
            self.pending = self.pending[FRAME:]
            emitted.extend(self._frame(frame, FRAME))
        self.pending = self.pending.copy()
        return emitted

    def finish(self):
        if self.closed:
            return []
        emitted = []
        if len(self.pending):
            emitted.extend(self._frame(np.pad(self.pending, (0, FRAME - len(self.pending))), len(self.pending)))
        emitted.extend(self._emit(self.cursor, "end_of_stream"))
        self.pending = np.empty(0, np.float32)
        self.closed = True
        self.detector.reset()
        return emitted

    def cancel(self):
        # Cancel emits nothing and discards both incomplete frame and active candidate.
        self.pending = np.empty(0, np.float32)
        self.start = None
        self.closed = True
        self.detector.reset()


class SegmentCommitLedger:
    """Prevent duplicate/late segment commits without deleting repeated text.

    Construct a new ledger per session. No text, audio or unbounded ID set is stored.
    """
    def __init__(self):
        self.sequence = 0
        self.end = 0

    def accept(self, segment):
        if (segment["sequence"] != self.sequence + 1 or segment["start_sample"] < self.end
                or segment["end_sample"] <= segment["start_sample"]):
            return False
        self.sequence = segment["sequence"]
        self.end = segment["end_sample"]
        return True


def review_reasons(segment):
    """Conservative PoC review flags, not an ASR confidence or fact validator."""
    reasons = []
    if segment["end_sample"] - segment["start_sample"] < 1.2 * RATE:
        reasons.append("short_audio_under_1.2s")
    if segment["reason"] == "max_duration" or segment.get("follows_duration_split", False):
        reasons.append("forced_split_or_continuation")
    return reasons
