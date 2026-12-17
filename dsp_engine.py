"""Real-time stereo DSP for AuraSim Pro.

All IIR sections use the RBJ Audio EQ Cookbook. Persistent scipy sosfilt
state is kept independently for left and right channels; preset changes are
rendered by two engines and linearly crossfaded over exactly one block.
"""
from __future__ import annotations

import json
import math
import re
import threading
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Iterable

import numpy as np
from scipy.integrate import trapezoid
from scipy.signal import butter, sosfilt, sosfreqz

ROOT = Path(__file__).resolve().parent
FREQUENCIES = np.geomspace(20.0, 20000.0, 256)
LOUDNESS_FREQUENCIES = np.geomspace(20.0, 20000.0, 4096)
LOUDNESS_LOG_FREQUENCIES = np.log(LOUDNESS_FREQUENCIES)
REFERENCE_HEADROOM_DB = -8.5
LIMITER_THRESHOLD = 10.0 ** (-1.0 / 20.0)


@dataclass(frozen=True)
class FilterSpec:
    kind: str
    fc: float
    gain_db: float
    q: float = 0.707


@dataclass
class EngineConfig:
    source_id: str = "airpods4_anc"
    target_id: str = "hd800s"
    source_enabled: bool = True
    target_enabled: bool = True
    intensity: float = 1.0
    low_safety: bool = True
    low_cap_db: float = 8.0
    bypass: bool = False
    crossfeed: str = "off"
    player: str = "transparent"
    player_amount: float = 0.35
    volume: float = 0.8
    strict_loudness: bool = True

    def normalized(self) -> "EngineConfig":
        data = asdict(self)
        data["intensity"] = float(np.clip(self.intensity, 0.0, 1.5))
        data["low_cap_db"] = float(np.clip(self.low_cap_db, 0.0, 12.0))
        data["player_amount"] = float(np.clip(self.player_amount, 0.0, 1.0))
        data["volume"] = float(np.clip(self.volume, 0.0, 1.5))
        data["strict_loudness"] = bool(self.strict_loudness)
        if data["crossfeed"] not in {"off", "light", "medium"}:
            data["crossfeed"] = "off"
        if data["player"] not in {"transparent", "tube", "analog", "nos"}:
            data["player"] = "transparent"
        return EngineConfig(**data)


@dataclass
class ParsedEQ:
    preamp_db: float
    filters: list[FilterSpec]


@dataclass
class CompiledConfig:
    config: EngineConfig
    sample_rate: int
    sos: np.ndarray
    tone_sos: np.ndarray
    gain_db: float
    loudness_comp_db: float
    safety_preamp_db: float
    frequencies: np.ndarray
    source_db: np.ndarray
    target_db: np.ndarray
    total_db: np.ndarray
    filter_count: int
    limited_low_frequency: bool = False

    def graph_payload(self) -> dict[str, Any]:
        return {
            "frequencies": self.frequencies.tolist(),
            "source": self.source_db.tolist(),
            "target": self.target_db.tolist(),
            "total": self.total_db.tolist(),
            "gain_db": self.gain_db,
            "loudness_comp_db": self.loudness_comp_db,
            "safety_preamp_db": self.safety_preamp_db,
            "strict_loudness": self.config.strict_loudness,
            "reference_headroom_db": (
                REFERENCE_HEADROOM_DB if self.config.strict_loudness else self.safety_preamp_db
            ),
            "filter_count": self.filter_count,
            "limited_low_frequency": self.limited_low_frequency,
        }


class PresetLibrary:
    def __init__(self, data_dir: Path = ROOT / "data") -> None:
        self.data_dir = data_dir
        self.presets: dict[str, dict[str, Any]] = {}
        self.reload()

    def reload(self) -> None:
        loaded: dict[str, dict[str, Any]] = {}
        for filename in ("bundled_presets.json", "custom_presets.json", "custom_sources.json"):
            path = self.data_dir / filename
            if not path.exists():
                continue
            payload = json.loads(path.read_text(encoding="utf-8"))
            for preset in payload.get("presets", []):
                loaded[preset["id"]] = preset
        self.presets = loaded

    def get(self, preset_id: str) -> dict[str, Any]:
        if preset_id not in self.presets:
            raise KeyError(f"未加载的耳机预设：{preset_id}")
        return self.presets[preset_id]

    def list(self, role: str | None = None) -> list[dict[str, Any]]:
        return [
            {k: v for k, v in p.items() if k != "text"}
            for p in self.presets.values() if role is None or p["role"] == role
        ]


def parse_autoeq(text: str) -> ParsedEQ:
    """Parse Equalizer APO compatible AutoEq ParametricEQ.txt."""
    preamp = 0.0
    filters: list[FilterSpec] = []
    for line in text.splitlines():
        line = line.strip()
        match = re.match(r"^Preamp:\s*([+-]?[\d.]+)\s*dB", line, re.I)
        if match:
            preamp = float(match.group(1))
            continue
        match = re.match(
            r"^Filter\s+\d+:\s+ON\s+(PK|LSC|HSC|LS|HS)\s+"
            r"Fc\s+([\d.]+)\s*Hz\s+Gain\s+([+-]?[\d.]+)\s*dB\s+Q\s+([\d.]+)",
            line, re.I,
        )
        if match:
            kind, fc, gain, q = match.groups()
            filters.append(FilterSpec(kind.upper(), float(fc), float(gain), float(q)))
    if text.strip() and not filters:
        raise ValueError("AutoEq 文件中没有可用的 PK/LSC/HSC 滤波器")
    return ParsedEQ(preamp, filters)


def rbj_sos(spec: FilterSpec, sample_rate: int) -> np.ndarray:
    """Return one normalized second-order section [b0,b1,b2,a0,a1,a2]."""
    kind = spec.kind.upper()
    fc = float(np.clip(spec.fc, 5.0, sample_rate * 0.49))
    gain = float(np.clip(spec.gain_db, -60.0, 60.0))
    q = max(0.05, spec.q)
    a = 10.0 ** (gain / 40.0)
    w0 = 2.0 * np.pi * fc / sample_rate
    cw, sw = np.cos(w0), np.sin(w0)

    if kind == "PK":
        alpha = sw / (2.0 * q)
        b0, b1, b2 = 1 + alpha * a, -2 * cw, 1 - alpha * a
        a0, a1, a2 = 1 + alpha / a, -2 * cw, 1 - alpha / a
    elif kind in {"LSC", "LS", "HSC", "HS"}:
        # Convert AutoEq/Equalizer APO Q to the cookbook shelf slope S.
        # Q=1/sqrt(2) maps exactly to S=1.
        denominator = a + 1.0 / a
        slope = 1.0 / max(0.02, 1.0 + (1.0 / (q * q) - 2.0) / denominator)
        alpha = sw / 2.0 * np.sqrt((a + 1.0 / a) * (1.0 / slope - 1.0) + 2.0)
        two_root_a_alpha = 2.0 * np.sqrt(a) * alpha
        if kind in {"LSC", "LS"}:
            b0 = a * ((a + 1) - (a - 1) * cw + two_root_a_alpha)
            b1 = 2 * a * ((a - 1) - (a + 1) * cw)
            b2 = a * ((a + 1) - (a - 1) * cw - two_root_a_alpha)
            a0 = (a + 1) + (a - 1) * cw + two_root_a_alpha
            a1 = -2 * ((a - 1) + (a + 1) * cw)
            a2 = (a + 1) + (a - 1) * cw - two_root_a_alpha
        else:
            b0 = a * ((a + 1) + (a - 1) * cw + two_root_a_alpha)
            b1 = -2 * a * ((a - 1) + (a + 1) * cw)
            b2 = a * ((a + 1) + (a - 1) * cw - two_root_a_alpha)
            a0 = (a + 1) - (a - 1) * cw + two_root_a_alpha
            a1 = 2 * ((a - 1) - (a + 1) * cw)
            a2 = (a + 1) - (a - 1) * cw - two_root_a_alpha
    else:
        raise ValueError(f"不支持的滤波器：{kind}")
    sos = np.array([b0, b1, b2, a0, a1, a2], dtype=np.float64)
    sos /= sos[3]
    sos[3] = 1.0
    if not np.all(np.isfinite(sos)):
        raise ValueError("滤波器系数出现非有限值")
    return sos


def specs_to_sos(specs: Iterable[FilterSpec], sample_rate: int) -> np.ndarray:
    sections = [rbj_sos(s, sample_rate) for s in specs if abs(s.gain_db) > 1e-8]
    return np.asarray(sections, dtype=np.float64).reshape((-1, 6))


def response_db(sos: np.ndarray, sample_rate: int, frequencies: np.ndarray = FREQUENCIES) -> np.ndarray:
    if len(sos) == 0:
        return np.zeros_like(frequencies, dtype=np.float64)
    _, response = sosfreqz(sos, worN=frequencies, fs=sample_rate)
    magnitude = np.maximum(np.abs(response), 1e-12)
    return 20.0 * np.log10(magnitude)


def k_weight_sos(sample_rate: int) -> np.ndarray:
    """ITU-R BS.1770-4 high-shelf and RLB high-pass, designed for any rate."""
    shelf_fc, shelf_gain, shelf_q = 1681.974450955533, 3.999843853973347, 0.7071752369554196
    k = math.tan(math.pi * shelf_fc / sample_rate)
    vh = 10.0 ** (shelf_gain / 20.0)
    vb = vh ** 0.499666774155
    a0 = 1.0 + k / shelf_q + k * k
    shelf = np.array([
        (vh + vb * k / shelf_q + k * k) / a0,
        2.0 * (k * k - vh) / a0,
        (vh - vb * k / shelf_q + k * k) / a0,
        1.0,
        2.0 * (k * k - 1.0) / a0,
        (1.0 - k / shelf_q + k * k) / a0,
    ])
    hp_fc, hp_q = 38.13547087602444, 0.5003270373238773
    k = math.tan(math.pi * hp_fc / sample_rate)
    a0 = 1.0 + k / hp_q + k * k
    high_pass = np.array([
        1.0, -2.0, 1.0, 1.0,
        2.0 * (k * k - 1.0) / a0,
        (1.0 - k / hp_q + k * k) / a0,
    ])
    return np.stack((shelf, high_pass))


def pink_k_weighted_power(
    response: np.ndarray, sample_rate: int, frequencies: np.ndarray = LOUDNESS_FREQUENCIES,
) -> float:
    """Integrate a dB magnitude response with pink PSD on a logarithmic grid.

    Pink PSD (1/f) times df cancels f when integrating against d(ln f).
    """
    k_power = 10.0 ** (response_db(k_weight_sos(sample_rate), sample_rate, frequencies) / 10.0)
    power = 10.0 ** (np.asarray(response, dtype=np.float64) / 10.0)
    log_frequencies = LOUDNESS_LOG_FREQUENCIES if frequencies is LOUDNESS_FREQUENCIES else np.log(frequencies)
    return float(trapezoid(power * k_power, x=log_frequencies))


def volume_to_gain(volume: float) -> float:
    """0–100% is linear amplitude; 100–150% maps smoothly from 0 to +6 dB."""
    value = float(np.clip(volume, 0.0, 1.5))
    if value <= 1.0:
        return value
    return 10.0 ** (((value - 1.0) * 12.0) / 20.0)


def limit_low_frequency_boost(
    specs: list[FilterSpec], sample_rate: int, cap_db: float,
) -> tuple[list[FilterSpec], bool]:
    """Scale positive bass sections until net response below 60 Hz is capped."""
    probe = np.geomspace(20.0, 59.9, 32)
    if len(specs) == 0 or np.max(response_db(specs_to_sos(specs, sample_rate), sample_rate, probe)) <= cap_db:
        return specs, False
    candidates = [i for i, s in enumerate(specs) if s.gain_db > 0 and s.fc <= 150]
    if not candidates:
        return specs, False

    def scaled(factor: float) -> list[FilterSpec]:
        return [
            replace(s, gain_db=s.gain_db * factor) if i in candidates else s
            for i, s in enumerate(specs)
        ]

    low, high = 0.0, 1.0
    for _ in range(32):
        middle = (low + high) / 2.0
        candidate_specs = scaled(middle)
        peak = np.max(response_db(specs_to_sos(candidate_specs, sample_rate), sample_rate, probe))
        if peak > cap_db:
            high = middle
        else:
            low = middle
    return scaled(low), True


def player_tone_sos(player: str, sample_rate: int) -> np.ndarray:
    if player == "analog":
        return specs_to_sos([
            FilterSpec("LSC", 180, 1.2, 0.707),
            FilterSpec("HSC", 8000, 0.65, 0.707),
        ], sample_rate)
    if player == "nos":
        return butter(2, min(14000, sample_rate * 0.45), btype="lowpass", fs=sample_rate, output="sos")
    return np.empty((0, 6), dtype=np.float64)


def compile_configuration(
    config: EngineConfig, library: PresetLibrary, sample_rate: int = 48000,
) -> CompiledConfig:
    config = config.normalized()
    source_preset = library.get(config.source_id)
    target_preset = library.get(config.target_id)
    active = not config.bypass
    source_specs: list[FilterSpec] = []
    target_specs: list[FilterSpec] = []
    if active and config.source_enabled and not source_preset.get("neutral"):
        source_specs = parse_autoeq(source_preset["text"]).filters
    if active and config.target_enabled and not target_preset.get("neutral"):
        target_specs = [
            replace(s, gain_db=-s.gain_db * config.intensity)
            for s in parse_autoeq(target_preset["text"]).filters
        ]
    source_sos = specs_to_sos(source_specs, sample_rate)
    target_sos = specs_to_sos(target_specs, sample_rate)
    combined = source_specs + target_specs
    limited = False
    if active and config.low_safety:
        combined, limited = limit_low_frequency_boost(combined, sample_rate, config.low_cap_db)
    sos = specs_to_sos(combined, sample_rate)
    tone_sos = player_tone_sos(config.player if active else "transparent", sample_rate)

    total_without_gain = response_db(sos, sample_rate) + response_db(tone_sos, sample_rate)
    if config.strict_loudness:
        loudness_response = (
            response_db(sos, sample_rate, LOUDNESS_FREQUENCIES)
            + response_db(tone_sos, sample_rate, LOUDNESS_FREQUENCIES)
        )
        weighted_power = pink_k_weighted_power(loudness_response, sample_rate)
        reference_power = pink_k_weighted_power(
            np.zeros_like(LOUDNESS_FREQUENCIES), sample_rate,
        )
        loudness_comp = 10.0 * math.log10(reference_power / max(weighted_power, 1e-20))
        safety_preamp = REFERENCE_HEADROOM_DB
    else:
        mid_mask = (FREQUENCIES >= 200) & (FREQUENCIES <= 4000)
        mid_gain = float(np.mean(total_without_gain[mid_mask]))
        loudness_comp = -mid_gain
        peak_after_loudness = float(np.max(total_without_gain + loudness_comp))
        safety_preamp = -max(0.0, peak_after_loudness)
    gain_db = loudness_comp + safety_preamp

    return CompiledConfig(
        config=config,
        sample_rate=sample_rate,
        sos=sos,
        tone_sos=tone_sos,
        gain_db=gain_db,
        loudness_comp_db=loudness_comp,
        safety_preamp_db=safety_preamp,
        frequencies=FREQUENCIES.copy(),
        source_db=response_db(source_sos, sample_rate),
        target_db=response_db(target_sos, sample_rate),
        total_db=total_without_gain + gain_db,
        filter_count=len(combined) + len(tone_sos),
        limited_low_frequency=limited,
    )


class DSPChain:
    """One immutable compiled preset with mutable streaming channel states."""

    def __init__(self, compiled: CompiledConfig) -> None:
        self.compiled = compiled
        self.eq_zi = [np.zeros((len(compiled.sos), 2)) for _ in range(2)]
        self.tone_zi = [np.zeros((len(compiled.tone_sos), 2)) for _ in range(2)]
        self.crossfeed_state = np.zeros(2)
        self.crossfeed_lp = 0.0
        self.crossfeed_mix = 0.0
        if not compiled.config.bypass and compiled.config.crossfeed == "light":
            self.crossfeed_lp = 1.0 - math.exp(-2 * math.pi * 700 / compiled.sample_rate)
            self.crossfeed_mix = 0.12
        elif not compiled.config.bypass and compiled.config.crossfeed == "medium":
            self.crossfeed_lp = 1.0 - math.exp(-2 * math.pi * 600 / compiled.sample_rate)
            self.crossfeed_mix = 0.22

    @staticmethod
    def _filter_stereo(
        block: np.ndarray, sos: np.ndarray, states: list[np.ndarray],
    ) -> np.ndarray:
        if len(sos) == 0:
            return block
        result = np.empty_like(block)
        for channel in range(2):
            result[:, channel], states[channel] = sosfilt(sos, block[:, channel], zi=states[channel])
        return result

    def process(self, block: np.ndarray) -> np.ndarray:
        dry = np.asarray(block, dtype=np.float64)
        y = self._filter_stereo(dry, self.compiled.sos, self.eq_zi)
        if self.crossfeed_mix:
            low = self.crossfeed_state + self.crossfeed_lp * (y - self.crossfeed_state)
            self.crossfeed_state = low.copy()
            y = y * (1.0 - self.crossfeed_mix) + low[:, ::-1] * self.crossfeed_mix
        y = self._filter_stereo(y, self.compiled.tone_sos, self.tone_zi)
        y = y * (10.0 ** (self.compiled.gain_db / 20.0))

        player = "transparent" if self.compiled.config.bypass else self.compiled.config.player
        amount = self.compiled.config.player_amount
        if player == "tube" and amount > 0:
            drive = 1.0 + 3.0 * amount
            bias = 0.08 * amount
            wet = np.tanh(drive * (y + bias)) - np.tanh(drive * bias)
            wet /= max(1e-9, np.tanh(drive))
            y = y * (1.0 - amount) + wet * amount
        elif player == "analog" and amount > 0:
            harmonic = 0.06 * amount
            wet = np.tanh(y * (1.0 + harmonic) + harmonic) - math.tanh(harmonic)
            y = (1.0 - 0.2 * amount) * y + 0.2 * amount * wet
        return y


def soft_limiter(block: np.ndarray, threshold: float = LIMITER_THRESHOLD) -> np.ndarray:
    """Stay sample-for-sample linear below -1 dBFS; smoothly contain only peaks above it."""
    magnitude = np.abs(block)
    over = magnitude > threshold
    if not np.any(over):
        return block
    result = block.copy()
    result[over] = np.sign(block[over]) * (
        threshold + (1.0 - threshold) * np.tanh((magnitude[over] - threshold) / (1.0 - threshold))
    )
    return result


class ShortTermLoudnessMeter:
    """Stateful stereo BS.1770 meter with a three-second sliding energy window."""

    def __init__(self, sample_rate: int, window_seconds: float = 3.0) -> None:
        self.sample_rate = sample_rate
        self.capacity = int(round(sample_rate * window_seconds))
        self.sos = k_weight_sos(sample_rate)
        self.zi = [np.zeros((len(self.sos), 2)) for _ in range(2)]
        self.energy_history = np.zeros((self.capacity, 2), dtype=np.float64)
        self.energy_sums = np.zeros(2, dtype=np.float64)
        self.write_pos = 0
        self.total_frames = 0
        self._lock = threading.Lock()

    def _value_locked(self) -> float | None:
        energy = float(np.sum(self.energy_sums))
        if not self.total_frames or energy <= 1e-20:
            return None
        return -0.691 + 10.0 * math.log10(energy / self.total_frames)

    def update(self, block: np.ndarray) -> float | None:
        frames = len(block)
        if not frames:
            return self.short_term_loudness()
        filtered = np.empty((frames, 2), dtype=np.float64)
        for channel in range(2):
            filtered[:, channel], self.zi[channel] = sosfilt(
                self.sos, block[:, channel], zi=self.zi[channel],
            )
        energy = filtered * filtered
        with self._lock:
            if frames >= self.capacity:
                self.energy_history[:] = energy[-self.capacity:]
                self.energy_sums = np.sum(self.energy_history, axis=0)
                self.write_pos = 0
                self.total_frames = self.capacity
                return self._value_locked()
            first = min(frames, self.capacity - self.write_pos)
            slices = (
                (self.write_pos, first, energy[:first]),
                (0, frames - first, energy[first:]),
            )
            for start, size, values in slices:
                if not size:
                    continue
                end = start + size
                self.energy_sums -= np.sum(self.energy_history[start:end], axis=0)
                self.energy_history[start:end] = values
                self.energy_sums += np.sum(values, axis=0)
            self.write_pos = (self.write_pos + frames) % self.capacity
            self.total_frames = min(self.capacity, self.total_frames + frames)
            self.energy_sums = np.maximum(self.energy_sums, 0.0)
            return self._value_locked()

    def short_term_loudness(self) -> float | None:
        with self._lock:
            return self._value_locked()


class RealtimeEngine:
    def __init__(self, library: PresetLibrary, config: EngineConfig | None = None, sample_rate: int = 48000) -> None:
        self.library = library
        self.sample_rate = sample_rate
        self._lock = threading.Lock()
        self.active = DSPChain(compile_configuration(config or EngineConfig(), library, sample_rate))
        self.previous: DSPChain | None = None
        self.fade_position = 0
        self._last_volume = volume_to_gain(self.active.compiled.config.volume)
        self.loudness_meter = ShortTermLoudnessMeter(sample_rate)
        self.callback_count = 0
        self.xrun_count = 0

    @property
    def compiled(self) -> CompiledConfig:
        return self.active.compiled

    def configure(self, config: EngineConfig) -> CompiledConfig:
        compiled = compile_configuration(config, self.library, self.sample_rate)
        replacement = DSPChain(compiled)
        with self._lock:
            self.previous = self.active
            self.active = replacement
            self.fade_position = 0
        return compiled

    def reset_sample_rate(self, sample_rate: int) -> None:
        config = self.compiled.config
        with self._lock:
            self.sample_rate = sample_rate
            self.active = DSPChain(compile_configuration(config, self.library, sample_rate))
            self.previous = None
            self.fade_position = 0
            self.loudness_meter = ShortTermLoudnessMeter(sample_rate)

    def process(self, block: np.ndarray) -> tuple[np.ndarray, dict[str, Any]]:
        with self._lock:
            active, previous = self.active, self.previous
            fade_position = self.fade_position
            volume = volume_to_gain(active.compiled.config.volume)
            loudness_meter = self.loudness_meter
        frames = block.shape[0]
        wet = active.process(block)
        if previous is not None:
            old = previous.process(block)
            ramp = np.linspace(0.0, 1.0, frames, endpoint=True)[:, None]
            wet = old * (1.0 - ramp) + wet * ramp
            fade_position += frames
            with self._lock:
                self.fade_position = fade_position
                if fade_position >= frames:
                    self.previous = None
        volume_ramp = np.linspace(self._last_volume, volume, frames)[:, None]
        self._last_volume = volume
        wet *= volume_ramp
        raw_peak = float(np.max(np.abs(wet))) if wet.size else 0.0
        limiter_active = raw_peak > LIMITER_THRESHOLD
        output = soft_limiter(wet)
        # float32 can round an asymptotic 1.0 to exactly full scale; retain one
        # final LSB of digital headroom so physical output never clips.
        output = np.clip(output, -0.999, 0.999)
        output = np.nan_to_num(output, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)
        peaks = np.max(np.abs(output), axis=0) if output.size else np.zeros(2)
        rms = np.sqrt(np.mean(output.astype(np.float64) ** 2, axis=0)) if output.size else np.zeros(2)
        meter = {
            "peak": peaks.tolist(),
            "rms": rms.tolist(),
            "clip": raw_peak >= 1.0,
            "limiter_active": limiter_active,
            "short_term_lufs": loudness_meter.update(output),
            "loudness_comp_db": active.compiled.loudness_comp_db,
            "reference_headroom_db": active.compiled.safety_preamp_db,
            "frames": frames,
        }
        self.callback_count += 1
        return output, meter


def abx_p_value(correct: int, total: int = 10) -> float:
    """Two-sided exact binomial test under the null hypothesis p=0.5."""
    if not 0 <= correct <= total or total <= 0:
        raise ValueError("ABX 次数无效")
    probabilities = np.array([
        math.comb(total, k) * (0.5 ** total) for k in range(total + 1)
    ])
    observed = probabilities[correct]
    return float(min(1.0, np.sum(probabilities[probabilities <= observed + 1e-15])))
