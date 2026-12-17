"""Decoupled, observable BlackHole input and physical-output audio engine.

Rules enforced here:
- detach stream references under the state lock, abort/close after releasing it;
- no FFT, JSON serialization or printing in PortAudio callbacks;
- only an explicit, quiesced user reset may terminate/initialize PortAudio;
- clock drift is handled by continuous sample interpolation, not block dropping.
"""
from __future__ import annotations

import math
import platform
import threading
import time
from collections import deque
from datetime import datetime
from types import SimpleNamespace
from typing import Any

import numpy as np
import sounddevice as sd

from dsp_engine import RealtimeEngine


class AudioBusyError(RuntimeError):
    pass


class AudioTimeoutError(RuntimeError):
    pass


class _SessionCancelled(RuntimeError):
    pass


def adaptive_resample(block: np.ndarray, output_frames: int) -> np.ndarray:
    """Linear ±sample drift compensation with no NaN or out-of-range reads."""
    input_frames = len(block)
    if input_frames == output_frames:
        return np.asarray(block, dtype=np.float32)
    if input_frames < 2 or output_frames < 2:
        return np.zeros((output_frames, 2), dtype=np.float32)
    source_x = np.arange(input_frames, dtype=np.float64)
    target_x = np.linspace(0.0, input_frames - 1.0, output_frames)
    output = np.empty((output_frames, 2), dtype=np.float64)
    output[:, 0] = np.interp(target_x, source_x, block[:, 0])
    output[:, 1] = np.interp(target_x, source_x, block[:, 1])
    return np.nan_to_num(output, nan=0.0, posinf=0.0, neginf=0.0).astype(np.float32)


class RingBuffer:
    """Non-blocking stereo ring with priming and continuous PI clock control."""

    MIN_RATIO = 0.9994
    MAX_RATIO = 1.0006
    _PROPORTIONAL_GAIN = 0.003
    _INTEGRAL_GAIN = 0.001
    _SMOOTHING_SECONDS = 0.25

    def __init__(
        self,
        capacity_frames: int = 16384,
        target_frames: int | None = None,
        sample_rate: int = 48000,
        target_buffer_ms: float = 180.0,
    ) -> None:
        if capacity_frames < 4:
            raise ValueError("RingBuffer capacity must be at least four frames")
        self.capacity = capacity_frames
        self.sample_rate = sample_rate
        requested_target = target_frames if target_frames is not None else round(
            sample_rate * target_buffer_ms / 1000
        )
        self.target = max(2, min(int(requested_target), capacity_frames - 2))
        self.target_buffer_ms = self.target / sample_rate * 1000
        self.data = np.zeros((capacity_frames, 2), dtype=np.float32)
        self._lock = threading.Lock()
        self.read_pos = 0.0
        self.write_pos = 0
        self.count = 0.0
        self.primed = False
        self.drift_adjustments = 0
        self.drift_samples = 0.0
        self.overflow_count = 0
        self.write_drop_count = 0
        self.read_busy_count = 0
        self.resample_ratio = 1.0
        self._integral = 0.0
        self._allocate_scratch(min(capacity_frames, 4096))

    def _allocate_scratch(self, frames: int) -> None:
        self._scratch_frames = frames
        self._grid = np.arange(frames, dtype=np.float64)
        self._positions = np.empty(frames, dtype=np.float64)
        self._floors = np.empty(frames, dtype=np.float64)
        self._indices0 = np.empty(frames, dtype=np.intp)
        self._indices1 = np.empty(frames, dtype=np.intp)
        self._neighbors0 = np.empty((frames, 2), dtype=np.float32)
        self._neighbors1 = np.empty((frames, 2), dtype=np.float32)
        self._scratch = np.empty((frames, 2), dtype=np.float32)

    def _reset_controller(self) -> None:
        self.resample_ratio = 1.0
        self._integral = 0.0

    def _update_ratio(self, frames: int) -> None:
        error_seconds = (self.count - self.target) / self.sample_rate
        elapsed = frames / self.sample_rate
        proportional = self._PROPORTIONAL_GAIN * error_seconds
        integral_limit = (self.MAX_RATIO - 1.0) / self._INTEGRAL_GAIN
        candidate = max(-integral_limit, min(
            integral_limit, self._integral + error_seconds * elapsed,
        ))
        unlimited = 1.0 + proportional + self._INTEGRAL_GAIN * self._integral
        # Do not keep integrating in the direction of an already saturated output.
        if not (
            (unlimited > self.MAX_RATIO and error_seconds > 0)
            or (unlimited < self.MIN_RATIO and error_seconds < 0)
        ):
            self._integral = candidate
        desired = 1.0 + proportional + self._INTEGRAL_GAIN * self._integral
        desired = max(self.MIN_RATIO, min(self.MAX_RATIO, desired))
        alpha = 1.0 - math.exp(-elapsed / self._SMOOTHING_SECONDS)
        smoothed = self.resample_ratio + (desired - self.resample_ratio) * alpha
        self.resample_ratio = max(self.MIN_RATIO, min(self.MAX_RATIO, smoothed))

    def write(self, block: np.ndarray) -> None:
        # A bounded two-millisecond wait is cheaper than dropping an entire
        # input block when the output is finishing its short interpolation.
        if not self._lock.acquire(blocking=False) and not self._lock.acquire(timeout=0.002):
            self.write_drop_count += 1
            return
        try:
            block = np.asarray(block, dtype=np.float32)
            size = len(block)
            if size >= self.capacity:
                block = block[-self.capacity:]
                size = self.capacity
                self.read_pos = float(self.write_pos)
                self.count = 0.0
            overflow = max(0.0, self.count + size - self.capacity)
            if overflow:
                # Only the minimum stale samples are evicted at a true overflow.
                self.read_pos = (self.read_pos + overflow) % self.capacity
                self.count -= overflow
                self.overflow_count += 1
            first = min(size, self.capacity - self.write_pos)
            self.data[self.write_pos:self.write_pos + first] = block[:first]
            remaining = size - first
            if remaining:
                self.data[:remaining] = block[first:]
            self.write_pos = (self.write_pos + size) % self.capacity
            self.count += size
        finally:
            self._lock.release()

    def read_adaptive(self, frames: int) -> tuple[np.ndarray | None, str]:
        """Read exactly `frames` stereo samples using adjacent-sample interpolation."""
        if not self._lock.acquire(blocking=False):
            if self.primed:
                self.read_busy_count += 1
            return None, "busy"
        try:
            if frames < 0:
                raise ValueError("frames must be non-negative")
            if frames == 0:
                return self._scratch[:0], "ok"
            if not self.primed:
                if self.count < self.target:
                    return None, "priming"
                self.primed = True
                self._reset_controller()

            self._update_ratio(frames)
            ratio = self.resample_ratio
            available_ratio = self.count / frames
            interpolation_limit = (
                (self.count - 1.0) / (frames - 1) if frames > 1 else ratio
            )
            # A sub-sample PI adjustment must not turn an otherwise full block
            # into an XRun; consume only what is actually available, including
            # the right neighbor needed by the final interpolated sample.
            ratio = min(ratio, available_ratio, interpolation_limit)
            if ratio < self.MIN_RATIO:
                self.primed = False
                self._reset_controller()
                return None, "underflow"
            self.resample_ratio = ratio
            consumed = ratio * frames
            read_fraction = self.read_pos % 1.0
            end = read_fraction + ratio * (frames - 1)
            end_floor = math.floor(end)
            required = end_floor + 1 + int(end - end_floor > 1e-9)
            available_from_floor = self.count + read_fraction
            if available_from_floor + 1e-6 < required:
                self.primed = False
                self._reset_controller()
                return None, "underflow"

            if frames > self._scratch_frames:
                self._allocate_scratch(frames)
            positions = self._positions[:frames]
            floors = self._floors[:frames]
            np.multiply(self._grid[:frames], ratio, out=positions)
            positions += self.read_pos
            np.floor(positions, out=floors)
            np.subtract(positions, floors, out=positions)
            indices0 = self._indices0[:frames]
            indices1 = self._indices1[:frames]
            indices0[:] = floors
            indices0 %= self.capacity
            np.add(indices0, 1, out=indices1)
            indices1 %= self.capacity
            neighbors0 = self._neighbors0[:frames]
            neighbors1 = self._neighbors1[:frames]
            np.take(self.data, indices0, axis=0, out=neighbors0)
            np.take(self.data, indices1, axis=0, out=neighbors1)
            neighbors1 -= neighbors0
            np.multiply(neighbors1, positions[:, None], out=neighbors1, casting="unsafe")
            output = self._scratch[:frames]
            np.add(neighbors0, neighbors1, out=output)
            np.nan_to_num(output, copy=False, nan=0.0, posinf=0.0, neginf=0.0)

            self.read_pos = (self.read_pos + consumed) % self.capacity
            self.count = max(0.0, self.count - consumed)
            adjustment = (ratio - 1.0) * frames
            if abs(adjustment) > 1e-9:
                self.drift_adjustments += 1
                self.drift_samples += adjustment
            return output, "ok"
        finally:
            self._lock.release()

    def read(self, frames: int) -> np.ndarray:
        """Compatibility helper; priming and true underruns return silence."""
        block, _ = self.read_adaptive(frames)
        if block is None:
            return np.zeros((frames, 2), dtype=np.float32)
        return block

    def clear(self) -> None:
        with self._lock:
            self.read_pos = 0.0
            self.write_pos = 0
            self.count = 0.0
            self.data.fill(0)
            self.primed = False
            self._reset_controller()

    def reset_diagnostics(self) -> None:
        with self._lock:
            self.drift_adjustments = 0
            self.drift_samples = 0.0
            self.overflow_count = 0
            self.write_drop_count = 0
            self.read_busy_count = 0

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "level_percent": round(self.count / self.capacity * 100, 1),
                "target_percent": round(self.target / self.capacity * 100, 1),
                "target_buffer_ms": round(self.target_buffer_ms, 1),
                "frames": round(self.count, 3),
                "capacity_frames": self.capacity,
                "drift_adjustments": self.drift_adjustments,
                "drift_samples": round(self.drift_samples, 3),
                "micro_adjustments": self.drift_adjustments,
                "micro_absorbed_frames": round(self.drift_samples, 3),
                "resample_ratio": round(self.resample_ratio, 9),
                "resample_ppm": round((self.resample_ratio - 1.0) * 1_000_000, 3),
                "ring_overflow": self.overflow_count,
                "write_drop": self.write_drop_count,
                "read_busy": self.read_busy_count,
                "primed": self.primed,
            }


def resolve_named_device(
    devices: list[dict[str, Any]], name: str, direction: str,
) -> dict[str, Any] | None:
    """Resolve duplicate macOS names by direction, then stereo and sample rate."""
    channel_key = "max_input_channels" if direction == "input" else "max_output_channels"
    candidates = [
        device for device in devices
        if device["name"].casefold() == name.casefold() and device[channel_key] > 0
    ]
    if not candidates:
        return None
    return max(
        candidates,
        key=lambda device: (
            device[channel_key] >= 2,
            float(device["default_samplerate"]),
        ),
    )


def platform_audio_hint() -> str:
    system = platform.system()
    if system == "Windows":
        return "使用前请安装 VB-Cable，并将 Windows 默认播放设备切至 CABLE Output（确认非静音）"
    if system == "Linux":
        return "使用前请在 PipeWire/PulseAudio 中选择物理输出的 Monitor 环回设备（确认非静音）"
    return "使用前请手动将 macOS 声音输出切至 BlackHole 2ch（并确认其音量非静音）"


def diagnostic_message(error: Exception | str, output_name: str = "输出设备") -> str:
    reason = str(error)
    lower = reason.casefold()
    if "airpods" in lower or "airpods" in output_name.casefold():
        device = output_name if "airpods" in output_name.casefold() else "AirPods"
        return f"{device} 未就绪：{reason}。排查：1. 戴上耳机并确认蓝牙已连接；2. 点击顶部“刷新/重置引擎”；3. 重新启动音频。"
    if "sample rate" in lower or "samplerate" in lower or "采样率" in reason:
        return f"采样率不匹配：{reason}。排查：1. 打开音频 MIDI 设置；2. 将 BlackHole 与输出设备统一为 48kHz 双声道；3. 重置引擎后重试。"
    if "permission" in lower or "authorized" in lower or "权限" in reason:
        return f"macOS 麦克风权限未开启：{reason}。排查：1. 系统设置→隐私与安全性→麦克风；2. 允许 AuraSim Pro/Python；3. 重启客户端。"
    if "未找到" in reason or "不可用" in reason or "不存在" in reason:
        return f"音频设备未就绪：{reason}。排查：1. 确认 BlackHole 2ch 与 {output_name or '物理输出'} 已连接；2. 点击“刷新/重置引擎”获取最新设备 ID；3. 重新启动。"
    return f"音频引擎异常：{reason}。排查：1. 检查 BlackHole 音量与蓝牙连接；2. 点击“刷新/重置引擎”；3. 若仍失败，复制诊断报告。"


class AudioManager:
    WATCHDOG_INTERVAL = 1.0
    MAX_RECONNECT_FAILURES = 3

    def __init__(self, engine: RealtimeEngine) -> None:
        self.engine = engine
        self.in_stream: sd.InputStream | None = None
        self.out_stream: sd.OutputStream | None = None
        self._all_streams: set[Any] = set()
        self._state_lock = threading.Lock()
        self._transition_lock = threading.Lock()
        self._telemetry_lock = threading.Lock()
        self._session_event = threading.Event()
        self._session_event.set()
        self._generation = 0
        self._state = "IDLE"
        self._phase = "空闲"
        self._running = False
        self._desired_running = False
        self._watchdog_thread: threading.Thread | None = None
        self._watchdog_generation = -1
        self._ring = RingBuffer()
        self._latest_audio = np.zeros((2048, 2), dtype=np.float32)
        compiled = getattr(engine, "compiled", None)
        self._latest_meter: dict[str, Any] = {
            "peak": [0.0, 0.0], "rms": [0.0, 0.0], "clip": False, "frames": 0,
            "short_term_lufs": None,
            "loudness_comp_db": getattr(compiled, "loudness_comp_db", None),
            "reference_headroom_db": getattr(compiled, "safety_preamp_db", None),
            "limiter_active": False,
        }
        self.last_error = ""
        self.input_device: int | None = None
        self.output_device: int | None = None
        self._input_name = "CABLE Output" if platform.system() == "Windows" else "Monitor" if platform.system() == "Linux" else "BlackHole 2ch"
        self._output_name = "AirPods 4"
        self._output_channels = 2
        self._notice = ""
        self._sample_rate = 48000
        self._latency_ms: float | None = None
        self.blocksize = 2048
        self._stability_mode = False
        self._target_buffer_ms = 180.0

        self._dsp_total_ms = 0.0
        self._dsp_blocks = 0
        self._dsp_peak_ms = 0.0
        self._block_budget_ms = self.blocksize / self._sample_rate * 1000
        self._ring_underflow = 0
        self._portaudio_xrun = 0
        self._upstream_drops = 0
        self._upstream_heard = False
        self._upstream_silence_since: float | None = None
        self._upstream_silence_counters: tuple[int, ...] | None = None
        self._events: deque[dict[str, str]] = deque(maxlen=20)
        self._pending_events: deque[tuple[float, str, str]] = deque(maxlen=100)

    @staticmethod
    def devices() -> list[dict[str, Any]]:
        hostapis = sd.query_hostapis()
        result = []
        for index, raw in enumerate(sd.query_devices()):
            item = dict(raw)
            item.update({
                "id": index,
                "hostapi": hostapis[item["hostapi"]]["name"],
                "default_samplerate": float(item["default_samplerate"]),
            })
            result.append(item)
        return result

    @classmethod
    def preferred_devices(cls) -> dict[str, int | None]:
        devices = cls.devices()
        inputs = [d for d in devices if d["max_input_channels"] >= 2]
        outputs = [d for d in devices if d["max_output_channels"] >= 2]

        def choose(items: list[dict[str, Any]], terms: tuple[str, ...]) -> int | None:
            for term in terms:
                match = next((d for d in items if term in d["name"].casefold()), None)
                if match:
                    return int(match["id"])
            return int(items[0]["id"]) if items else None

        system = platform.system()
        if system == "Windows":
            wasapi_in = [d for d in inputs if "wasapi" in d["hostapi"].casefold()]
            wasapi_out = [d for d in outputs if "wasapi" in d["hostapi"].casefold()]
            return {
                "input": choose(wasapi_in or inputs, ("cable output", "vb-cable", "cable")),
                "output": choose(wasapi_out or outputs, ("airpods", "headphones", "耳机", "扬声器")),
            }
        if system == "Linux":
            monitor_inputs = [d for d in inputs if "monitor" in d["name"].casefold()]
            return {
                "input": choose(monitor_inputs or inputs, ("monitor", "pipewire", "pulseaudio")),
                "output": choose(outputs, ("airpods", "headphones", "耳机", "扬声器")),
            }
        return {
            "input": choose(inputs, ("blackhole 2ch", "blackhole")),
            "output": choose(outputs, ("airpods 4", "airpods", "headphones", "扬声器")),
        }

    @property
    def running(self) -> bool:
        with self._state_lock:
            return self._running

    def _record_event(self, kind: str, message: str, timestamp: float | None = None) -> None:
        moment = datetime.fromtimestamp(timestamp) if timestamp else datetime.now()
        self._events.append({
            "time": moment.isoformat(timespec="milliseconds"), "kind": kind, "message": message,
        })

    def _register_stream(self, stream: Any) -> None:
        with self._state_lock:
            self._all_streams.add(stream)

    def _abort_and_close(self, stream: Any) -> None:
        """Never call while holding _state_lock or RingBuffer._lock."""
        if stream is None:
            return
        try:
            stream.abort()
        except Exception:
            pass
        try:
            stream.close()
        except Exception:
            pass
        with self._state_lock:
            self._all_streams.discard(stream)

    def _close_session(self, session: Any) -> None:
        if session is not None:
            self._abort_and_close(session.in_stream)
            self._abort_and_close(session.out_stream)

    def _set_phase(self, state: str, phase: str, event: threading.Event | None = None) -> None:
        if event is not None and event.is_set():
            return
        with self._state_lock:
            if event is None or event is self._session_event:
                self._state = state
                self._phase = phase

    def _callbacks(self, ring: RingBuffer, event: threading.Event, output_channels: int = 2):
        def input_callback(indata: np.ndarray, frames: int, _time: Any, status: Any) -> None:
            if event.is_set():
                return
            if status:
                self._portaudio_xrun += 1
                self.engine.xrun_count += 1
            stereo = np.asarray(indata[:, :2], dtype=np.float32)
            if stereo.shape[1] < 2:
                stereo = np.repeat(stereo, 2, axis=1)
            self._monitor_upstream(stereo, time.monotonic())
            ring.write(stereo)

        def output_callback(outdata: np.ndarray, frames: int, _time: Any, status: Any) -> None:
            started = time.perf_counter()
            try:
                if event.is_set():
                    outdata.fill(0)
                    return
                if status:
                    self._portaudio_xrun += 1
                    self.engine.xrun_count += 1
                block, ring_status = ring.read_adaptive(frames)
                if block is None:
                    outdata.fill(0)
                    if ring_status == "underflow":
                        self._ring_underflow += 1
                    return
                output, meter = self.engine.process(block)
                if output_channels == 1:
                    np.mean(output, axis=1, out=outdata[:, 0])
                else:
                    outdata[:, :2] = output
                if self._telemetry_lock.acquire(blocking=False):
                    try:
                        self._latest_audio = output.copy()
                        self._latest_meter = meter
                    finally:
                        self._telemetry_lock.release()
            except Exception as exc:
                outdata.fill(0)
                self.last_error = f"音频回调已保护性静音：{exc}"
            finally:
                if not event.is_set():
                    elapsed = (time.perf_counter() - started) * 1000
                    self._dsp_total_ms += elapsed
                    self._dsp_blocks += 1
                    self._dsp_peak_ms = max(self._dsp_peak_ms, elapsed)
                    self._block_budget_ms = frames / self._sample_rate * 1000

        return input_callback, output_callback

    def _monitor_upstream(self, block: np.ndarray, now: float) -> None:
        rms = float(np.sqrt(np.mean(block.astype(np.float64) ** 2)) + 1e-15)
        db = 20 * np.log10(rms)
        if db > -45:
            silence_since = self._upstream_silence_since
            if self._upstream_heard and silence_since is not None:
                duration = now - silence_since
                before = self._upstream_silence_counters
                current = (
                    self._ring_underflow, self._ring.overflow_count, self._portaudio_xrun,
                    self._ring.write_drop_count, self._ring.read_busy_count,
                )
                if 0.08 <= duration <= 2.0 and before == current:
                    self._upstream_drops += 1
                    self._pending_events.append((
                        time.time(), "upstream",
                        f"检测到上游断流 {duration * 1000:.0f}ms；本地 Ring/PortAudio 均无异常",
                    ))
            self._upstream_heard = True
            self._upstream_silence_since = None
            self._upstream_silence_counters = None
        elif db < -90 and self._upstream_heard:
            if self._upstream_silence_since is None:
                self._upstream_silence_since = now
                self._upstream_silence_counters = (
                    self._ring_underflow, self._ring.overflow_count, self._portaudio_xrun,
                    self._ring.write_drop_count, self._ring.read_busy_count,
                )
            elif now - self._upstream_silence_since > 2.0:
                self._upstream_heard = False
                self._upstream_silence_since = None
                self._upstream_silence_counters = None
        elif self._upstream_silence_since is not None:
            self._upstream_silence_since = None
            self._upstream_silence_counters = None

    def _open_session(
        self,
        input_id: int | None,
        output_id: int | None,
        blocksize: int,
        event: threading.Event,
        names: tuple[str, str] | None = None,
        stability_mode: bool = False,
    ) -> Any:
        self._set_phase("STARTING", "正在校验设备...", event)
        devices = self.devices()
        if names:
            input_device = resolve_named_device(devices, names[0], "input")
            output_device = resolve_named_device(devices, names[1], "output")
            if input_device is None:
                raise RuntimeError(f"未找到支持输入的设备 {names[0]}；设备可能已休眠或旧 ID 已失效")
            if output_device is None:
                raise RuntimeError(f"未找到支持输出的设备 {names[1]}；设备可能已休眠或旧 ID 已失效")
        else:
            try:
                input_device, output_device = devices[input_id], devices[output_id]  # type: ignore[index]
            except (IndexError, TypeError) as exc:
                raise ValueError("音频设备不存在，请刷新设备列表") from exc
        if input_device["max_input_channels"] < 1:
            raise ValueError(f"输入设备 {input_device['name']} 没有可用输入声道")
        if output_device["max_output_channels"] < 1:
            raise ValueError(f"输出设备 {output_device['name']} 没有可用输出声道（可能误选为蓝牙麦克风）")
        if any(t in input_device["name"].casefold() for t in ("airpods", "bluetooth", "蓝牙")):
            raise ValueError("禁止将蓝牙耳机作为输入；macOS 输入必须选择 BlackHole 2ch")
        if input_device["id"] == output_device["id"]:
            raise ValueError("输入与输出不能使用同一设备")
        if event.is_set():
            raise _SessionCancelled()

        sample_rate = int(round(output_device["default_samplerate"]))
        input_channels = min(2, int(input_device["max_input_channels"]))
        output_channels = min(2, int(output_device["max_output_channels"]))
        self._notice = (
            f"{output_device['name']} 当前仅支持单声道，已自动混音降级；恢复立体声后可点刷新/重置引擎"
            if output_channels == 1 else ""
        )
        self._record_event(
            "match",
            f"输入 ({input_device['id']}, {input_device['name']}, in={input_device['max_input_channels']}, "
            f"out={input_device['max_output_channels']}, sr={input_device['default_samplerate']}) | "
            f"输出 ({output_device['id']}, {output_device['name']}, in={output_device['max_input_channels']}, "
            f"out={output_device['max_output_channels']}, sr={output_device['default_samplerate']})",
        )
        self.engine.reset_sample_rate(sample_rate)
        target_buffer_ms = 240.0 if stability_mode else 180.0
        target_frames = round(sample_rate * target_buffer_ms / 1000)
        normal_target_frames = round(sample_rate * 0.180)
        normal_capacity = max(
            blocksize * 16, normal_target_frames + 8192, round(sample_rate * 0.500),
        )
        capacity_frames = max(
            round(sample_rate * 0.750),
            normal_capacity + target_frames - normal_target_frames,
        ) if stability_mode else normal_capacity
        ring = RingBuffer(
            capacity_frames=capacity_frames,
            target_frames=target_frames,
            sample_rate=sample_rate,
            target_buffer_ms=target_buffer_ms,
        )
        input_callback, output_callback = self._callbacks(ring, event, output_channels)
        self._set_phase("STARTING", f"连接 {input_device['name']}...", event)
        input_stream = sd.InputStream(
            device=input_device["id"], samplerate=sample_rate, blocksize=blocksize,
            channels=input_channels, dtype="float32", latency="high", callback=input_callback,
        )
        self._register_stream(input_stream)
        output_stream = None
        try:
            self._set_phase("STARTING", f"连接 {output_device['name']}...", event)
            output_stream = sd.OutputStream(
                device=output_device["id"], samplerate=sample_rate, blocksize=0,
                channels=output_channels, dtype="float32", latency="high", callback=output_callback,
            )
            self._register_stream(output_stream)
            if event.is_set():
                raise _SessionCancelled()
            input_stream.start()
            if event.is_set():
                raise _SessionCancelled()
            self._set_phase("STARTING", "正在建立音频时钟...", event)
            output_stream.start()
            latency_ms = round(float(output_stream.latency) * 1000, 1)
            return SimpleNamespace(
                in_stream=input_stream, out_stream=output_stream, ring=ring,
                sample_rate=sample_rate, latency_ms=latency_ms,
                input_id=input_device["id"], output_id=output_device["id"],
                input_name=input_device["name"], output_name=output_device["name"],
                blocksize=blocksize, output_channels=output_channels,
                stability_mode=stability_mode, target_buffer_ms=target_buffer_ms,
            )
        except Exception:
            self._abort_and_close(input_stream)
            self._abort_and_close(output_stream)
            raise

    def _publish_session(self, session: Any, generation: int, event: threading.Event) -> bool:
        with self._state_lock:
            valid = generation == self._generation and self._desired_running and not event.is_set()
            if valid:
                self.in_stream = session.in_stream
                self.out_stream = session.out_stream
                self._ring = session.ring
                self._sample_rate = session.sample_rate
                self._latency_ms = session.latency_ms
                self.input_device = session.input_id
                self.output_device = session.output_id
                self._input_name = session.input_name
                self._output_name = session.output_name
                self._output_channels = session.output_channels
                self.blocksize = session.blocksize
                self._stability_mode = session.stability_mode
                self._target_buffer_ms = session.target_buffer_ms
                self._running = True
                self._state = "RUNNING"
                self._phase = "运行正常"
            return valid

    def start(
        self,
        input_id: int | None,
        output_id: int | None,
        blocksize: int = 2048,
        input_name: str | None = None,
        output_name: str | None = None,
        stability_mode: bool = False,
    ) -> dict[str, Any]:
        if blocksize not in {512, 1024, 2048}:
            raise ValueError("blocksize 仅支持 512 / 1024 / 2048")
        transition_lock = self._transition_lock
        if not transition_lock.acquire(blocking=False):
            raise AudioBusyError("音频设备正在切换，请稍候或点击刷新/重置引擎")
        session = None
        generation = -1
        event = self._session_event
        try:
            with self._state_lock:
                already_running = self._running
                if not already_running:
                    self._desired_running = True
                    self._session_event.set()
                    event = threading.Event()
                    self._session_event = event
                    self._generation += 1
                    generation = self._generation
                    self._state = "STARTING"
                    self._phase = "正在校验设备..."
                    self.last_error = ""
                    self._notice = ""
                    self._stability_mode = stability_mode
                    self._target_buffer_ms = 240.0 if stability_mode else 180.0
                    stale_streams = (self.in_stream, self.out_stream)
                    self.in_stream = self.out_stream = None
            if already_running:
                return self.status()
            self._record_event("start", "开始按设备名称解析最新 ID")
            self._abort_and_close(stale_streams[0])
            self._abort_and_close(stale_streams[1])
            names = (input_name, output_name) if input_name and output_name else None
            session = self._open_session(
                input_id, output_id, blocksize, event, names=names,
                stability_mode=stability_mode,
            )
            if not self._publish_session(session, generation, event):
                self._close_session(session)
                return self.status()
            self._ensure_watchdog(generation, event)
            self._record_event("running", f"音频运行：{session.input_name} → {session.output_name}")
            return self.status()
        except _SessionCancelled:
            self._close_session(session)
            return self.status()
        except Exception as exc:
            self._close_session(session)
            message = diagnostic_message(exc, output_name or self._output_name)
            with self._state_lock:
                if generation == self._generation:
                    self._running = False
                    self._desired_running = False
                    self._state = "ERROR"
                    self._phase = "启动失败"
                    self.last_error = message
                    self._session_event.set()
            self._record_event("error", message)
            raise RuntimeError(message) from exc
        finally:
            transition_lock.release()

    def set_stability_mode(self, enabled: bool) -> dict[str, Any]:
        enabled = bool(enabled)
        with self._state_lock:
            running = self._running
            input_name = self._input_name
            output_name = self._output_name
            blocksize = self.blocksize
            if not running:
                self._stability_mode = enabled
                self._target_buffer_ms = 240.0 if enabled else 180.0
        if not running:
            return self.status()
        self.stop()
        return self.start(
            None, None, blocksize=blocksize,
            input_name=input_name, output_name=output_name,
            stability_mode=enabled,
        )

    def stop(self) -> dict[str, Any]:
        try:
            with self._state_lock:
                self._generation += 1
                self._desired_running = False
                self._running = False
                self._state = "STOPPING"
                self._phase = "正在断开音频流..."
                in_stream, out_stream = self.in_stream, self.out_stream
                self.in_stream = self.out_stream = None
                event = self._session_event
                event.set()
                ring = self._ring
                self._latency_ms = None
                self._notice = ""
            self._abort_and_close(in_stream)
            self._abort_and_close(out_stream)
            ring.clear()
            with self._telemetry_lock:
                self._latest_audio.fill(0)
                compiled = getattr(self.engine, "compiled", None)
                self._latest_meter = {
                    "peak": [0.0, 0.0], "rms": [0.0, 0.0], "clip": False, "frames": 0,
                    "short_term_lufs": None,
                    "loudness_comp_db": getattr(compiled, "loudness_comp_db", None),
                    "reference_headroom_db": getattr(compiled, "safety_preamp_db", None),
                    "limiter_active": False,
                }
            self._record_event("stop", "音频流已安全 abort/close")
        finally:
            with self._state_lock:
                if self._state == "STOPPING":
                    self._state = "IDLE"
                    self._phase = "已停止"
        return self.status()

    def interrupt(self, reason: str) -> dict[str, Any]:
        """Invalidate a timed-out operation without acquiring its stuck lock."""
        with self._state_lock:
            self._generation += 1
            self._desired_running = False
            self._running = False
            self._state = "ERROR"
            self._phase = "操作超时"
            self.last_error = diagnostic_message(reason, self._output_name)
            streams = list(self._all_streams)
            self.in_stream = self.out_stream = None
            self._session_event.set()
            self._transition_lock = threading.Lock()
        for stream in streams:
            self._abort_and_close(stream)
        self._record_event("error", self.last_error)
        return self.status()

    def force_reset(self) -> dict[str, Any]:
        """User-only PortAudio reset after every registered stream is closed."""
        with self._state_lock:
            self._generation += 1
            self._desired_running = False
            self._running = False
            self._state = "STOPPING"
            self._phase = "正在安全重置 PortAudio..."
            streams = list(self._all_streams)
            self.in_stream = self.out_stream = None
            self._session_event.set()
            self._transition_lock = threading.Lock()
        try:
            for stream in streams:
                self._abort_and_close(stream)
            alive = [stream for stream in streams if getattr(stream, "active", False)]
            if alive:
                raise RuntimeError("仍有音频流存活，已拒绝重置 PortAudio")
            sd._terminate()
            sd._initialize()
            devices = self.devices()
            with self._state_lock:
                self._state = "IDLE"
                self._phase = "设备列表已安全刷新"
                self.last_error = ""
                self._notice = ""
            self._record_event("reset", "所有流已关闭；PortAudio 与蓝牙设备列表已重新初始化")
            return {"devices": devices, "preferred": self.preferred_devices(), "stream": self.status()}
        except Exception as exc:
            message = diagnostic_message(exc, self._output_name)
            with self._state_lock:
                self._state = "ERROR"
                self._phase = "重置失败"
                self.last_error = message
            self._record_event("error", message)
            raise RuntimeError(message) from exc

    def _ensure_watchdog(self, generation: int, event: threading.Event) -> None:
        with self._state_lock:
            if (
                self._watchdog_thread is not None and self._watchdog_thread.is_alive()
                and self._watchdog_generation == generation
            ):
                return
            if generation != self._generation or not self._desired_running:
                return
            thread = threading.Thread(
                target=self._watchdog_loop, args=(generation, event),
                name="AuraSim-Bluetooth-Watchdog", daemon=True,
            )
            self._watchdog_thread = thread
            self._watchdog_generation = generation
        thread.start()

    def _watchdog_loop(self, generation: int, event: threading.Event) -> None:
        failures = 0
        while not event.wait(self.WATCHDOG_INTERVAL):
            with self._state_lock:
                if generation != self._generation or not self._desired_running:
                    return
                in_stream, out_stream = self.in_stream, self.out_stream
            try:
                healthy = bool(in_stream and out_stream and in_stream.active and out_stream.active)
            except Exception:
                healthy = False
            if healthy:
                failures = 0
                continue
            reconnected = self._reconnect(generation, event)
            if reconnected is None:
                continue
            if reconnected:
                failures = 0
                continue
            failures += 1
            if failures >= self.MAX_RECONNECT_FAILURES:
                self._expire_session(generation, event)
                return

    def _reconnect(self, generation: int, event: threading.Event) -> bool | None:
        transition_lock = self._transition_lock
        if not transition_lock.acquire(blocking=False):
            return None
        session = None
        try:
            with self._state_lock:
                if generation != self._generation or not self._desired_running or event.is_set():
                    return None
                self._state = "STARTING"
                self._phase = "正在重新连接蓝牙设备..."
                self._running = False
                old_streams = (self.in_stream, self.out_stream)
                self.in_stream = self.out_stream = None
                names = (self._input_name, self._output_name)
                blocksize = self.blocksize
                stability_mode = self._stability_mode
            self._abort_and_close(old_streams[0])
            self._abort_and_close(old_streams[1])
            session = self._open_session(
                None, None, blocksize, event, names=names,
                stability_mode=stability_mode,
            )
            if not self._publish_session(session, generation, event):
                self._close_session(session)
                return None
            self._record_event("reconnect", "蓝牙音频流已按名称自动恢复")
            return True
        except _SessionCancelled:
            self._close_session(session)
            return None
        except Exception as exc:
            self._close_session(session)
            self.last_error = diagnostic_message(exc, self._output_name)
            self._record_event("error", self.last_error)
            return False
        finally:
            transition_lock.release()

    def _expire_session(self, generation: int, event: threading.Event) -> None:
        with self._state_lock:
            if generation != self._generation:
                return
            self._desired_running = False
            self._running = False
            self._state = "ERROR"
            self._phase = "设备重连失败"
            streams = (self.in_stream, self.out_stream)
            self.in_stream = self.out_stream = None
            self.last_error = "蓝牙看门狗连续重连 3 次失败。排查：1. 戴上 AirPods；2. 点击刷新/重置引擎；3. 重新启动。"
        event.set()
        self._abort_and_close(streams[0])
        self._abort_and_close(streams[1])
        self._record_event("error", self.last_error)

    def clear_diagnostics(self) -> None:
        self._dsp_total_ms = 0.0
        self._dsp_blocks = 0
        self._dsp_peak_ms = 0.0
        self._ring_underflow = 0
        self._portaudio_xrun = 0
        self._upstream_drops = 0
        self._upstream_heard = False
        self._upstream_silence_since = None
        self._upstream_silence_counters = None
        self.engine.xrun_count = 0
        self._ring.reset_diagnostics()
        self._events.clear()
        self._pending_events.clear()
        if self._state != "ERROR":
            self.last_error = ""
        self._record_event("clear", "诊断计数与事件日志已清空")

    def status(self) -> dict[str, Any]:
        with self._state_lock:
            ring = self._ring
            result = {
                "running": self._running,
                "busy": self._state in {"STARTING", "STOPPING"},
                "state": self._state,
                "phase": self._phase,
                "transition": "reconnecting" if self._phase == "正在重新连接蓝牙设备..." else None,
                "input_device": self.input_device,
                "output_device": self.output_device,
                "input_name": self._input_name,
                "output_name": self._output_name,
                "output_channels": self._output_channels,
                "notice": self._notice,
                "sample_rate": self._sample_rate,
                "blocksize": self.blocksize,
                "latency_ms": self._latency_ms,
                "buffer_ms": round(self.blocksize / self._sample_rate * 1000, 1),
                "stability_mode": self._stability_mode,
                "target_buffer_ms": round(self._target_buffer_ms, 1),
                "callbacks": self.engine.callback_count,
                "xruns": self._portaudio_xrun,
                "error": self.last_error,
            }
        ring_status = ring.snapshot()
        result.update({
            "resample_ratio": ring_status["resample_ratio"],
            "resample_ppm": ring_status["resample_ppm"],
            "primed": ring_status["primed"],
        })
        return result

    def diagnostics(self) -> dict[str, Any]:
        while self._pending_events:
            timestamp, kind, message = self._pending_events.popleft()
            self._record_event(kind, message, timestamp)
        ring = self._ring.snapshot()
        average = self._dsp_total_ms / self._dsp_blocks if self._dsp_blocks else 0.0
        ring_xrun = (
            self._ring_underflow + ring["ring_overflow"]
            + ring["write_drop"] + ring["read_busy"]
        )
        if self._state == "ERROR" or "回调已保护性静音" in self.last_error:
            health, label = "error", "✖ 故障告警"
        elif ring_xrun or self._portaudio_xrun or self._upstream_drops:
            count = ring_xrun + self._portaudio_xrun + self._upstream_drops
            health, label = "warning", f"▲ 偶发抖动 ({count})"
        elif self._running:
            health, label = "healthy", "● 运行健康"
        else:
            health, label = "idle", "● 引擎待命"
        if self._upstream_drops and not ring_xrun and not self._portaudio_xrun:
            conclusion = "本软件与蓝牙完全正常，检测到的卡顿来自网易云网络缓冲或切歌。"
        elif ring_xrun:
            conclusion = "检测到真实 Ring 数据缺口；请开启 240ms 蓝牙高稳模式。若仍增长，请检查 Python/DSP 负载与锁竞争计数。"
        elif self._portaudio_xrun:
            conclusion = "macOS CoreAudio 或 AirPods 蓝牙瞬时抖动；请留意 2.4GHz / USB-C 扩展坞干扰。"
        elif ring["micro_adjustments"]:
            conclusion = "时钟偏差已由连续采样微调吸收；未检测到真实 Ring、PortAudio 或上游断流。"
        else:
            conclusion = "当前未检测到本地缓冲、蓝牙掉帧或上游音源断流。"
        return {
            "health": health, "label": label, "conclusion": conclusion,
            "micro_adjustment_active": ring["micro_adjustments"] > 0,
            "dsp_average_ms": round(average, 3),
            "dsp_peak_ms": round(self._dsp_peak_ms, 3),
            "block_budget_ms": round(self._block_budget_ms, 2),
            "dsp_blocks": self._dsp_blocks,
            **ring,
            "ring_underflow": self._ring_underflow,
            "ring_xrun": ring_xrun,
            "portaudio_xrun": self._portaudio_xrun,
            "upstream_drops": self._upstream_drops,
            "events": list(self._events),
            "report_generated_at": datetime.now().isoformat(timespec="milliseconds"),
        }

    def telemetry(self) -> dict[str, Any]:
        with self._telemetry_lock:
            audio = self._latest_audio.copy()
            meter = dict(self._latest_meter)
        return {
            "meter": meter,
            "spectrum": spectrum_bands(audio, sample_rate=self._sample_rate),
            "stream": self.status(),
            "diagnostics": self.diagnostics(),
        }


def spectrum_bands(audio: np.ndarray, band_count: int = 96, sample_rate: int = 48000) -> list[float]:
    """FFT runs on the async telemetry side, never in a PortAudio callback."""
    if audio.ndim != 2 or audio.shape[0] == 0:
        return [-96.0] * band_count
    n_fft = 2048
    mono = np.mean(audio, axis=1, dtype=np.float64)
    if len(mono) >= n_fft:
        mono = mono[-n_fft:]
    else:
        mono = np.pad(mono, (n_fft - len(mono), 0))
    windowed = mono * np.hanning(n_fft)
    magnitudes = np.abs(np.fft.rfft(windowed)) / (n_fft / 2)
    fft_frequencies = np.fft.rfftfreq(n_fft, 1.0 / sample_rate)
    edges = np.geomspace(20, 20000, band_count + 1)
    result = np.full(band_count, -96.0)
    for i in range(band_count):
        lo, hi = edges[i], edges[i + 1]
        indices = np.where((fft_frequencies >= lo) & (fft_frequencies < hi))[0]
        if len(indices):
            peak = float(np.max(magnitudes[indices]))
            result[i] = max(-96.0, min(0.0, 20 * np.log10(peak + 1e-9)))
    return result.tolist()
