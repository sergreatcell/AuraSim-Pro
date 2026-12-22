import json
from pathlib import Path

import numpy as np
import pytest
from scipy.signal import sosfilt

from dsp_engine import (
    LIMITER_THRESHOLD,
    REFERENCE_HEADROOM_DB,
    CompiledConfig,
    DSPChain,
    EngineConfig,
    FilterSpec,
    PresetLibrary,
    RealtimeEngine,
    abx_p_value,
    compile_configuration,
    k_weight_sos,
    parse_autoeq,
    rbj_sos,
    response_db,
    soft_limiter,
    specs_to_sos,
    volume_to_gain,
)

DATA = Path(__file__).resolve().parents[1] / "data"


def test_real_bundle_is_complete_and_not_empty():
    payload = json.loads((DATA / "bundled_presets.json").read_text())
    presets = payload["presets"]
    assert len(presets) == 351
    measured = [p for p in presets if not p["neutral"]]
    assert len(measured) == 349
    targets = [p for p in presets if p["role"] == "target"]
    sources = [p for p in presets if p["role"] == "source"]
    assert len(targets) == 338
    assert len(sources) == 13
    assert set(payload["missing"]) == {
        "Apple AirPods 5", "Apple AirPods Pro 3", "Audio-Technica ATH-IM04",
        "Audio-Technica ATH-WP900", "FiiO JD7", "Grado GS1000e", "JVC HA-FX1200",
        "Ollo Audio S4X", "Sennheiser IE 100 Pro", "Sony MDR-EX650",
        "Subtonic Storm", "Vision Ears Phonix", "Westone Mach 60",
    }
    assert all(p["category"] and p["style"] for p in targets)
    categories = {category: sum(p["category"] == category for p in targets) for category in {
        "flagship_over_ear", "midfi_studio", "legend_iem", "reference_lifestyle",
    }}
    assert categories == {
        "flagship_over_ear": 74, "midfi_studio": 63, "legend_iem": 187, "reference_lifestyle": 14,
    }
    edm = [p for p in targets if "edm_clean_u" in p.get("tags", [])]
    assert len(edm) == 70
    assert all(p.get("price_cny") for p in edm if p["id"].startswith("edm_") and p["id"] != "edm_ie800")
    assert sum(bool(p.get("price_cny")) for p in edm) == len(edm)
    assert all("price_cny" in p and p["price_cny"] is not None for p in targets)
    assert all("price_note" not in p for p in targets)
    selected = {p["id"]: p["name"] for p in targets}
    assert selected["he1"] == "Sennheiser HE 1 Orpheus 2"
    assert selected["u12t_m15"] == "64 Audio U12t (m15 Apex module)"
    assert selected["ex1000"] == "Sony MDR-EX1000"
    sources_by_id = {p["id"]: p for p in sources}
    assert sources_by_id["he400se_source"]["autoeq_name"] == "HIFIMAN HE400se (stealth magnet)"
    assert sources_by_id["dt880_source"]["autoeq_name"] == "Beyerdynamic DT 880 (250 Ohm)"
    assert sources_by_id["dunu_dn2000j"]["autoeq_name"] == "DUNU DN2000J"
    assert sources_by_id["zero2_source"]["autoeq_name"] == "7Hz Salnotes Zero 2"
    assert sources_by_id["zero2_source"]["source_type"] == "sealed_iem"
    assert all(p["sha256"] and "Filter 1: ON" in p["text"] for p in measured)
    index = json.loads((DATA / "autoeq_index.json").read_text())
    assert index["count"] >= 6000


@pytest.mark.parametrize("kind,fc,gain,q", [
    ("PK", 1000, 6, 1.0),
    ("LSC", 105, 8, 0.7),
    ("HSC", 8000, -5, 0.8),
])
def test_rbj_sections_are_finite(kind, fc, gain, q):
    sos = rbj_sos(FilterSpec(kind, fc, gain, q), 48000)
    assert sos.shape == (6,)
    assert np.all(np.isfinite(sos))
    frequencies = np.geomspace(20, 20000, 128)
    assert np.all(np.isfinite(response_db(sos.reshape(1, 6), 48000, frequencies)))


def test_parse_autoeq_all_filter_kinds():
    parsed = parse_autoeq(
        "Preamp: -3.2 dB\n"
        "Filter 1: ON PK Fc 1000 Hz Gain 2.5 dB Q 1.2\n"
        "Filter 2: ON LSC Fc 100 Hz Gain 3.0 dB Q 0.7\n"
        "Filter 3: ON HSC Fc 9000 Hz Gain -2.0 dB Q 0.7\n"
    )
    assert parsed.preamp_db == -3.2
    assert [f.kind for f in parsed.filters] == ["PK", "LSC", "HSC"]


def test_stateful_chunked_filter_equals_single_block():
    library = PresetLibrary(DATA)
    compiled = compile_configuration(EngineConfig(), library)
    rng = np.random.default_rng(42)
    audio = rng.normal(0, 0.03, (4096, 2))
    whole = DSPChain(compiled).process(audio)
    chunked_chain = DSPChain(compiled)
    chunks = [chunked_chain.process(audio[i:i + 256]) for i in range(0, len(audio), 256)]
    chunked = np.concatenate(chunks)
    assert np.max(np.abs(whole - chunked)) < 1e-10
    assert np.all(np.isfinite(chunked))


def test_all_presets_have_no_nan_and_safe_peak():
    library = PresetLibrary(DATA)
    for preset in library.list("target"):
        compiled = compile_configuration(
            EngineConfig(target_id=preset["id"], intensity=1.5, strict_loudness=False), library,
        )
        assert np.all(np.isfinite(compiled.sos))
        assert np.all(np.isfinite(compiled.total_db))
        assert np.max(compiled.total_db) <= 0.001
        mid = (compiled.frequencies >= 200) & (compiled.frequencies <= 4000)
        raw_mid = np.mean((compiled.total_db - compiled.gain_db)[mid])
        assert raw_mid + compiled.loudness_comp_db == pytest.approx(0)


def test_low_frequency_net_boost_is_capped():
    library = PresetLibrary(DATA)
    for target in library.list("target"):
        compiled = compile_configuration(
            EngineConfig(target_id=target["id"], low_safety=True, low_cap_db=8), library,
        )
        low = compiled.frequencies < 60
        raw_low = compiled.total_db[low] - compiled.gain_db
        assert np.max(raw_low) <= 8.02


def test_realtime_limiter_and_crossfade_are_stable():
    library = PresetLibrary(DATA)
    engine = RealtimeEngine(library)
    rng = np.random.default_rng(7)
    loud = rng.normal(0, 1.8, (1024, 2))
    engine.configure(EngineConfig(target_id="susvara", player="tube", player_amount=0.8))
    output, meter = engine.process(loud)
    assert output.dtype == np.float32
    assert output.shape == loud.shape
    assert np.all(np.isfinite(output))
    assert np.max(np.abs(output)) < 1.0
    assert engine.previous is None  # one-block crossfade is complete
    assert meter["clip"]


def test_player_and_crossfeed_modes_run_statefully():
    library = PresetLibrary(DATA)
    for player in ("transparent", "tube", "analog", "nos"):
        for crossfeed in ("off", "light", "medium"):
            engine = RealtimeEngine(library, EngineConfig(player=player, crossfeed=crossfeed))
            audio = np.ones((1024, 2)) * 0.02
            first, _ = engine.process(audio)
            second, _ = engine.process(audio)
            assert np.all(np.isfinite(first)) and np.all(np.isfinite(second))
            assert np.max(np.abs(second)) <= 1.0


def test_abx_exact_binomial_p_value():
    assert abx_p_value(10, 10) == pytest.approx(2 / 1024)
    assert abx_p_value(9, 10) == pytest.approx(22 / 1024)
    assert abx_p_value(5, 10) == 1.0


def test_k_weighting_matches_bs1770_reference_coefficients():
    reference = np.array([
        [1.53512485958697, -2.69169618940638, 1.19839281085285, 1.0, -1.69065929318241, 0.73248077421585],
        [1.0, -2.0, 1.0, 1.0, -1.99004745483398, 0.99007225036621],
    ])
    np.testing.assert_allclose(k_weight_sos(48000), reference, atol=1e-12)
    assert np.all(np.isfinite(k_weight_sos(44100)))
    assert np.all(np.isfinite(k_weight_sos(96000)))


def test_strict_mode_uses_unified_headroom_for_every_target():
    library = PresetLibrary(DATA)
    for preset in library.list("target"):
        compiled = compile_configuration(
            EngineConfig(target_id=preset["id"], strict_loudness=True), library,
        )
        assert np.isfinite(compiled.loudness_comp_db)
        assert compiled.safety_preamp_db == REFERENCE_HEADROOM_DB
        assert compiled.gain_db == pytest.approx(
            compiled.loudness_comp_db + REFERENCE_HEADROOM_DB,
        )


def test_bypass_is_linear_and_volume_150_percent_is_plus_6_db():
    library = PresetLibrary(DATA)
    engine = RealtimeEngine(library, EngineConfig(
        bypass=True, player="tube", crossfeed="medium", volume=1.0,
    ))
    source = np.random.default_rng(5).normal(0, 0.02, (2048, 2))
    original = source.copy()
    output, meter = engine.process(source)

    np.testing.assert_array_equal(source, original)
    np.testing.assert_allclose(output, original * 10 ** (REFERENCE_HEADROOM_DB / 20), atol=1e-7)
    assert not meter["limiter_active"]
    assert volume_to_gain(1.0) == 1.0
    assert volume_to_gain(1.5) == pytest.approx(10 ** (6 / 20))


def test_soft_limiter_is_exactly_linear_below_minus_1_dbfs():
    block = np.linspace(-LIMITER_THRESHOLD, LIMITER_THRESHOLD, 2048).reshape(-1, 2)
    output = soft_limiter(block)
    assert output is block
    np.testing.assert_array_equal(output, block)


def bandlimited_pink_noise(sample_rate=48000, seconds=8):
    frames = sample_rate * seconds
    frequencies = np.fft.rfftfreq(frames, 1 / sample_rate)
    spectrum = np.zeros((len(frequencies), 2), dtype=complex)
    rng = np.random.default_rng(20261217)
    mask = (frequencies >= 20) & (frequencies <= 20000)
    for channel in range(2):
        noise = rng.normal(size=len(frequencies)) + 1j * rng.normal(size=len(frequencies))
        spectrum[mask, channel] = noise[mask] / np.sqrt(frequencies[mask])
    signal = np.fft.irfft(spectrum, n=frames, axis=0)
    signal *= 0.05 / np.sqrt(np.mean(signal ** 2, axis=0))
    return signal


def measure_stereo_lufs(block, sample_rate=48000):
    weighted = np.column_stack([
        sosfilt(k_weight_sos(sample_rate), block[:, channel]) for channel in range(2)
    ])
    return -0.691 + 10 * np.log10(np.sum(np.mean(weighted ** 2, axis=0)))


def test_extreme_presets_match_pink_noise_loudness_within_015_lu():
    sample_rate = 48000
    source = bandlimited_pink_noise(sample_rate)
    library = PresetLibrary(DATA)
    scenarios = [
        ("Bypass", {"bypass": True}),
        ("Harman Target", {"target_id": "harman"}),
        ("HD 800 S", {"target_id": "hd800s"}),
        ("Sony MDR-Z1R", {"target_id": "mdr_z1r"}),
        ("Shure SE535", {"target_id": "se535"}),
    ]
    loudness = []
    for _, options in scenarios:
        engine = RealtimeEngine(library, EngineConfig(
            volume=1.0, strict_loudness=True, player="transparent", crossfeed="off", **options,
        ))
        output = np.concatenate([
            engine.process(source[start:start + 2048])[0]
            for start in range(0, len(source), 2048)
        ])
        measured = measure_stereo_lufs(output[-3 * sample_rate:], sample_rate)
        loudness.append(measured)
        assert engine.loudness_meter.short_term_loudness() == pytest.approx(measured, abs=1e-4)
        assert np.max(np.abs(output)) < LIMITER_THRESHOLD

    assert max(loudness) - min(loudness) < 0.15
