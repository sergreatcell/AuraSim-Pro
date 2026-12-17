import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import numpy as np
import pytest

from audio_stream import (
    AudioBusyError,
    AudioManager,
    RingBuffer,
    resolve_named_device,
)


def manager_with_fake_engine():
    engine = SimpleNamespace(
        sample_rate=48000,
        callback_count=0,
        xrun_count=0,
        compiled=SimpleNamespace(loudness_comp_db=2.5, safety_preamp_db=-6.0),
    )
    return AudioManager(engine)


def test_stop_detaches_then_aborts_and_closes_without_manager_lock():
    manager = manager_with_fake_engine()
    streams = [MagicMock(), MagicMock()]
    manager.in_stream, manager.out_stream = streams
    manager._running = True
    manager._desired_running = True

    for stream in streams:
        stream.abort.side_effect = lambda: (_ for _ in ()).throw(
            AssertionError("state lock held")
        ) if manager._state_lock.locked() else None
        stream.close.side_effect = lambda: (_ for _ in ()).throw(
            AssertionError("state lock held")
        ) if manager._state_lock.locked() else None

    result = manager.stop()

    assert result["running"] is False
    assert manager.in_stream is None and manager.out_stream is None
    for stream in streams:
        stream.abort.assert_called_once_with()
        stream.close.assert_called_once_with()
        assert stream.mock_calls.index(call.abort()) < stream.mock_calls.index(call.close())


def test_start_reentry_fails_fast_without_querying_sounddevice():
    manager = manager_with_fake_engine()
    manager._transition_lock.acquire()
    try:
        with pytest.raises(AudioBusyError):
            manager.start(4, 1)
    finally:
        manager._transition_lock.release()


def test_watchdog_wait_is_interruptible():
    manager = manager_with_fake_engine()
    manager._generation = 1
    manager._desired_running = True
    event = threading.Event()
    thread = threading.Thread(target=manager._watchdog_loop, args=(1, event))
    started = time.perf_counter()
    thread.start()
    event.set()
    thread.join(timeout=0.25)
    assert not thread.is_alive()
    assert time.perf_counter() - started < 0.3


def test_ring_buffer_is_stereo_stateful_and_bounded():
    ring = RingBuffer(capacity_frames=512, target_frames=256)
    first = np.ones((256, 2), dtype=np.float32)
    second = np.ones((256, 2), dtype=np.float32)
    ring.write(first)
    ring.write(second)
    np.testing.assert_array_equal(ring.read(256), first)
    np.testing.assert_array_equal(ring.read(256), second)
    silent = ring.read(256)
    assert np.max(np.abs(silent)) == 0
    ring.write(np.ones((1024, 2), dtype=np.float32))
    assert ring.count == ring.capacity


def test_sample_interpolation_is_stable_for_1000_consecutive_blocks():
    ring = RingBuffer(capacity_frames=512, target_frames=256)
    phase = 0
    previous = None
    for _ in range(1000):
        level = ring.count / ring.capacity
        input_frames = 68 if level < 0.68 else 60 if level > 0.9 else 64
        times = np.arange(phase, phase + input_frames) * 0.08
        block = (np.sin(times) * 0.8).astype(np.float32)
        phase += input_frames
        ring.write(np.column_stack((block, block)))
        result, status = ring.read_adaptive(64)
        if status == "priming":
            continue
        assert status == "ok"
        assert result.shape == (64, 2)
        assert np.all(np.isfinite(result))
        assert np.max(np.abs(result)) <= 0.8001
        assert np.max(np.abs(np.diff(result[:, 0]))) < 0.08
        if previous is not None:
            assert abs(result[0, 0] - previous) < 0.08
        previous = float(result[-1, 0])
    assert previous is not None
    assert ring.drift_adjustments > 0
    assert ring.count >= 0
    assert isinstance(ring.read_pos, float)


def test_upstream_drop_requires_sound_silence_recovery_and_no_local_xrun():
    manager = manager_with_fake_engine()
    sound = np.full((128, 2), 0.2, dtype=np.float32)
    silence = np.zeros((128, 2), dtype=np.float32)
    manager._monitor_upstream(sound, 0.0)
    manager._monitor_upstream(silence, 0.1)
    manager._monitor_upstream(silence, 0.2)
    manager._monitor_upstream(sound, 0.35)
    assert manager._upstream_drops == 1
    manager._monitor_upstream(silence, 0.5)
    manager._monitor_upstream(sound, 0.65)
    assert manager._upstream_drops == 2


def test_force_reset_reinitializes_only_after_streams_close():
    manager = manager_with_fake_engine()
    stream = MagicMock()
    stream.active = False
    manager.in_stream = stream
    manager._all_streams.add(stream)
    with patch("audio_stream.sd._terminate") as terminate, patch("audio_stream.sd._initialize") as initialize:
        result = manager.force_reset()
    assert result["stream"]["state"] == "IDLE"
    stream.abort.assert_called_once_with()
    stream.close.assert_called_once_with()
    terminate.assert_called_once_with()
    initialize.assert_called_once_with()


def test_cross_platform_virtual_device_preferences():
    devices = [
        {"id": 0, "name": "CABLE Output", "max_input_channels": 2, "max_output_channels": 0, "hostapi": "MME"},
        {"id": 1, "name": "CABLE Output", "max_input_channels": 2, "max_output_channels": 0, "hostapi": "Windows WASAPI"},
        {"id": 2, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 2, "hostapi": "Windows WASAPI"},
        {"id": 3, "name": "Built-in Output", "max_input_channels": 0, "max_output_channels": 2, "hostapi": "CoreAudio"},
        {"id": 4, "name": "Built-in Output Monitor", "max_input_channels": 2, "max_output_channels": 0, "hostapi": "PulseAudio"},
        {"id": 5, "name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2, "hostapi": "CoreAudio"},
    ]
    with patch.object(AudioManager, "devices", return_value=devices):
        with patch("audio_stream.platform.system", return_value="Windows"):
            assert AudioManager.preferred_devices() == {"input": 1, "output": 2}
        with patch("audio_stream.platform.system", return_value="Linux"):
            assert AudioManager.preferred_devices()["input"] == 4
        with patch("audio_stream.platform.system", return_value="Darwin"):
            assert AudioManager.preferred_devices() == {"input": 5, "output": 2}


def test_failed_name_matching_sets_error_and_releases_transition():
    manager = manager_with_fake_engine()
    with pytest.raises(RuntimeError, match="AirPods"):
        manager.start(None, None, input_name="BlackHole 2ch", output_name="AirPods Offline")
    assert manager.status()["state"] == "ERROR"
    assert manager.status()["busy"] is False
    assert not manager._transition_lock.locked()


def test_duplicate_names_resolve_by_direction_then_stereo_and_sample_rate():
    devices = [
        {"id": 0, "name": "AirPods 4", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 16000.0},
        {"id": 1, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 1, "default_samplerate": 96000.0},
        {"id": 2, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 44100.0},
        {"id": 3, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
        {"id": 4, "name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2, "default_samplerate": 48000.0},
    ]

    assert resolve_named_device(devices, "BlackHole 2ch", "input")["id"] == 4
    assert resolve_named_device(devices, "airpods 4", "output")["id"] == 3
    assert resolve_named_device(devices, "AirPods 4", "input")["id"] == 0


def test_duplicate_name_without_directional_channel_is_rejected_or_mono_fallback():
    microphone_only = [
        {"id": 0, "name": "AirPods 4", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 16000.0},
    ]
    mono_output = [
        {"id": 1, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 1, "default_samplerate": 48000.0},
    ]

    assert resolve_named_device(microphone_only, "AirPods 4", "output") is None
    assert resolve_named_device(mono_output, "AirPods 4", "output")["id"] == 1


def test_mono_output_callback_writes_stereo_average():
    manager = manager_with_fake_engine()
    stereo = np.array([[1.0, -1.0], [0.5, 0.25]], dtype=np.float32)
    manager.engine.process = MagicMock(return_value=(stereo, {"peak": [1.0, 0.5]}))
    ring = MagicMock()
    ring.read_adaptive.return_value = (stereo, "ok")
    _, output_callback = manager._callbacks(ring, threading.Event(), output_channels=1)
    outdata = np.zeros((2, 1), dtype=np.float32)

    output_callback(outdata, 2, None, None)

    np.testing.assert_allclose(outdata[:, 0], np.mean(stereo, axis=1))


def test_mono_session_opens_one_output_channel_and_logs_full_matches():
    manager = manager_with_fake_engine()
    manager.engine.reset_sample_rate = MagicMock()
    devices = [
        {"id": 4, "name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2, "default_samplerate": 48000.0},
        {"id": 0, "name": "AirPods 4", "max_input_channels": 1, "max_output_channels": 0, "default_samplerate": 16000.0},
        {"id": 1, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 1, "default_samplerate": 48000.0},
    ]
    input_stream = MagicMock()
    output_stream = MagicMock(latency=0.01)
    with (
        patch.object(AudioManager, "devices", return_value=devices),
        patch("audio_stream.sd.InputStream", return_value=input_stream) as input_type,
        patch("audio_stream.sd.OutputStream", return_value=output_stream) as output_type,
    ):
        session = manager._open_session(
            None, None, 2048, threading.Event(), names=("BlackHole 2ch", "AirPods 4"),
        )

    assert input_type.call_args.kwargs["channels"] == 2
    assert input_type.call_args.kwargs["blocksize"] == 2048
    assert output_type.call_args.kwargs["channels"] == 1
    assert output_type.call_args.kwargs["blocksize"] == 0
    assert output_type.call_args.kwargs["latency"] == "high"
    assert output_type.call_args.kwargs["device"] == 1
    assert session.output_channels == 1
    assert "已自动混音降级" in manager.status()["notice"]
    match = next(event for event in manager.diagnostics()["events"] if event["kind"] == "match")
    assert "输入 (4, BlackHole 2ch, in=2, out=2, sr=48000.0)" in match["message"]
    assert "输出 (1, AirPods 4, in=0, out=1, sr=48000.0)" in match["message"]
    manager._close_session(session)


def test_priming_outputs_silence_without_dsp_or_xrun_then_true_underflow_reprimes():
    manager = manager_with_fake_engine()
    manager.engine.process = MagicMock(side_effect=lambda block: (block, {"frames": len(block)}))
    ring = RingBuffer(capacity_frames=128, target_frames=16)
    manager._ring = ring
    _, output_callback = manager._callbacks(ring, threading.Event())
    outdata = np.full((16, 2), 0.75, dtype=np.float32)

    ring.write(np.ones((8, 2), dtype=np.float32))
    output_callback(outdata, 16, None, None)
    assert np.count_nonzero(outdata) == 0
    manager.engine.process.assert_not_called()
    assert manager._ring_underflow == 0
    assert manager.engine.xrun_count == 0

    ring.write(np.ones((8, 2), dtype=np.float32))
    output_callback(outdata, 16, None, None)
    np.testing.assert_array_equal(outdata, np.ones_like(outdata))
    manager.engine.process.assert_called_once()
    assert ring.primed

    output_callback(outdata, 16, None, None)
    assert np.count_nonzero(outdata) == 0
    assert manager._ring_underflow == 1
    assert not ring.primed
    assert manager.engine.xrun_count == 0

    output_callback(outdata, 16, None, None)
    assert manager._ring_underflow == 1
    manager.engine.process.assert_called_once()

    ring.write(np.ones((16, 2), dtype=np.float32))
    output_callback(outdata, 16, None, None)
    assert manager.engine.process.call_count == 2
    assert ring.primed


def test_alternating_512_1024_2048_callbacks_wrap_without_nan_or_false_xrun():
    manager = manager_with_fake_engine()
    manager.engine.process = MagicMock(side_effect=lambda block: (block, {"frames": len(block)}))
    ring = RingBuffer(capacity_frames=16384, target_frames=2048)
    manager._ring = ring
    _, output_callback = manager._callbacks(ring, threading.Event())
    phase = 0

    def source(frames):
        nonlocal phase
        times = np.arange(phase, phase + frames, dtype=np.float64) * 0.01
        phase += frames
        mono = (np.sin(times) * 0.8).astype(np.float32)
        return np.column_stack((mono, -mono))

    ring.write(source(4096))
    for _ in range(90):
        for input_frames, output_frames in ((512, 2048), (1024, 1024), (2048, 512)):
            ring.write(source(input_frames))
            outdata = np.zeros((output_frames, 2), dtype=np.float32)
            output_callback(outdata, output_frames, None, None)
            assert outdata.shape == (output_frames, 2)
            assert np.all(np.isfinite(outdata))
            assert np.max(np.abs(outdata)) <= 0.8001
            assert ring.primed

    assert manager._ring_underflow == 0
    assert manager._portaudio_xrun == 0
    assert manager.engine.xrun_count == 0
    assert ring.overflow_count == 0
    assert ring.read_busy_count == 0
    assert ring.write_drop_count == 0


def test_resample_ratio_is_clamped_and_micro_adjustment_is_not_an_xrun():
    ring = RingBuffer(capacity_frames=4096, target_frames=64)
    ring.write(np.ones((256, 2), dtype=np.float32))
    result, status = ring.read_adaptive(32)
    assert status == "ok" and ring.primed

    ring.resample_ratio = 2.0
    result, status = ring.read_adaptive(32)
    assert status == "ok" and result.shape == (32, 2)
    assert ring.resample_ratio == RingBuffer.MAX_RATIO
    assert ring.snapshot()["resample_ppm"] == pytest.approx(600.0)

    ring.resample_ratio = 0.5
    result, status = ring.read_adaptive(32)
    assert status == "ok" and result.shape == (32, 2)
    assert ring.resample_ratio == RingBuffer.MIN_RATIO
    assert ring.snapshot()["resample_ppm"] == pytest.approx(-600.0)
    assert ring.drift_adjustments > 0

    manager = manager_with_fake_engine()
    manager._ring = ring
    manager._running = True
    diagnostics = manager.diagnostics()
    assert diagnostics["micro_adjustment_active"] is True
    assert diagnostics["micro_adjustments"] > 0
    assert diagnostics["ring_xrun"] == 0
    assert diagnostics["portaudio_xrun"] == 0
    assert diagnostics["upstream_drops"] == 0
    assert diagnostics["health"] == "healthy"


def test_lock_busy_is_visible_but_preprime_read_busy_is_not_an_xrun():
    manager = manager_with_fake_engine()
    ring = RingBuffer(capacity_frames=128, target_frames=16)
    manager._ring = ring
    block = np.ones((16, 2), dtype=np.float32)

    ring._lock.acquire()
    try:
        ring.write(block)
        result, status = ring.read_adaptive(4)
        assert result is None and status == "busy"
    finally:
        ring._lock.release()
    assert ring.write_drop_count == 1
    assert ring.read_busy_count == 0

    ring.write(block)
    result, status = ring.read_adaptive(4)
    assert status == "ok" and ring.primed
    ring._lock.acquire()
    try:
        result, status = ring.read_adaptive(4)
        assert result is None and status == "busy"
    finally:
        ring._lock.release()
    assert ring.read_busy_count == 1

    manager._running = True
    diagnostics = manager.diagnostics()
    assert diagnostics["write_drop"] == 1
    assert diagnostics["read_busy"] == 1
    assert diagnostics["ring_xrun"] == 2
    assert diagnostics["health"] == "warning"


def test_stability_capacity_and_target_margin_cover_normal_mode():
    manager = manager_with_fake_engine()
    manager.engine.reset_sample_rate = MagicMock()
    devices = [
        {"id": 4, "name": "BlackHole 2ch", "max_input_channels": 2, "max_output_channels": 2, "default_samplerate": 48000.0},
        {"id": 1, "name": "AirPods 4", "max_input_channels": 0, "max_output_channels": 2, "default_samplerate": 48000.0},
    ]
    with (
        patch.object(AudioManager, "devices", return_value=devices),
        patch("audio_stream.sd.InputStream", side_effect=lambda **_: MagicMock()) as input_type,
        patch("audio_stream.sd.OutputStream", side_effect=lambda **_: MagicMock(latency=0.01)) as output_type,
    ):
        normal = manager._open_session(
            None, None, 2048, threading.Event(), names=("BlackHole 2ch", "AirPods 4"),
        )
        high = manager._open_session(
            None, None, 2048, threading.Event(), names=("BlackHole 2ch", "AirPods 4"),
            stability_mode=True,
        )

    assert normal.target_buffer_ms == 180.0
    assert high.target_buffer_ms == 240.0
    assert normal.ring.capacity >= 48000 * 0.500
    assert high.ring.capacity >= 48000 * 0.750
    assert normal.ring.capacity >= 2048 * 16
    assert high.ring.capacity >= 2048 * 16
    assert high.ring.capacity - high.ring.target >= normal.ring.capacity - normal.ring.target
    assert all(item.kwargs["blocksize"] == 2048 for item in input_type.call_args_list)
    assert all(item.kwargs["blocksize"] == 0 for item in output_type.call_args_list)

    manager._generation = 1
    manager._desired_running = True
    assert manager._publish_session(high, 1, threading.Event())
    status = manager.status()
    assert status["stability_mode"] is True
    assert status["target_buffer_ms"] == 240.0
    assert status["primed"] is False
    assert status["resample_ratio"] == 1.0
    assert status["resample_ppm"] == 0.0
    manager.stop()
    manager._close_session(normal)


def test_set_stability_mode_saves_offline_and_restarts_running_by_name():
    manager = manager_with_fake_engine()
    status = manager.set_stability_mode(True)
    assert status["stability_mode"] is True
    assert status["target_buffer_ms"] == 240.0

    manager._running = True
    manager._input_name = "BlackHole 2ch"
    manager._output_name = "AirPods 4"
    manager.blocksize = 1024
    with (
        patch.object(manager, "stop", return_value={}) as stop,
        patch.object(manager, "start", return_value={"running": True}) as start,
    ):
        result = manager.set_stability_mode(False)
    assert result == {"running": True}
    stop.assert_called_once_with()
    start.assert_called_once_with(
        None, None, blocksize=1024,
        input_name="BlackHole 2ch", output_name="AirPods 4",
        stability_mode=False,
    )


def test_reconnect_preserves_stability_mode_and_blocksize():
    manager = manager_with_fake_engine()
    manager._generation = 3
    manager._desired_running = True
    manager._stability_mode = True
    manager._input_name = "BlackHole 2ch"
    manager._output_name = "AirPods 4"
    manager.blocksize = 1024
    event = threading.Event()

    with (
        patch.object(manager, "_open_session", return_value=MagicMock()) as open_session,
        patch.object(manager, "_publish_session", return_value=False),
        patch.object(manager, "_close_session"),
    ):
        assert manager._reconnect(3, event) is None
    assert open_session.call_args.args[:3] == (None, None, 1024)
    assert open_session.call_args.kwargs["names"] == ("BlackHole 2ch", "AirPods 4")
    assert open_session.call_args.kwargs["stability_mode"] is True


def test_idle_and_stopped_meter_include_current_compiled_loudness_defaults():
    manager = manager_with_fake_engine()
    meter = manager.telemetry()["meter"]
    assert meter["short_term_lufs"] is None
    assert meter["loudness_comp_db"] == 2.5
    assert meter["reference_headroom_db"] == -6.0
    assert meter["limiter_active"] is False

    manager._latest_meter.update({
        "short_term_lufs": -18.0,
        "loudness_comp_db": 99.0,
        "reference_headroom_db": 99.0,
        "limiter_active": True,
    })
    manager.engine.compiled.loudness_comp_db = 4.0
    manager.engine.compiled.safety_preamp_db = -9.0
    manager.stop()
    meter = manager.telemetry()["meter"]
    assert meter["short_term_lufs"] is None
    assert meter["loudness_comp_db"] == 4.0
    assert meter["reference_headroom_db"] == -9.0
    assert meter["limiter_active"] is False
