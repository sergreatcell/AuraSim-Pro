import json
import os
from dataclasses import asdict
from unittest.mock import patch

os.environ["AURASIM_NO_BROWSER"] = "1"

from fastapi.testclient import TestClient
import pytest

import app as server


client = TestClient(server.app)


@pytest.fixture(autouse=True)
def isolate_user_state(tmp_path):
    original_state = server.public_user_state()
    original_config = server.engine.compiled.config
    server.user_state.clear()
    server.user_state.update(server.DEFAULT_USER_STATE)
    server.engine.configure(server.EngineConfig())
    with patch.object(server, "USER_STATE_PATH", tmp_path / "user_state.json"):
        yield
    server.user_state.clear()
    server.user_state.update(original_state)
    server.engine.configure(original_config)


def test_home_and_state_are_available():
    response = client.get("/")
    assert response.status_code == 200
    assert "AURASIM" in response.text
    response = client.get("/api/state")
    assert response.status_code == 200
    data = response.json()
    assert data["autoeq_count"] >= 6000
    assert len(data["graph"]["frequencies"]) == 256
    assert data["config"]["strict_loudness"] is True
    assert data["graph"]["strict_loudness"] is True
    assert data["graph"]["reference_headroom_db"] == -8.5
    assert len(data["presets"]) >= 98
    assert isinstance(data["devices"], list)
    assert "active_category" in data["user_state"]
    assert "bypass" not in data["user_state"]


def test_presets_endpoint_returns_full_catalog():
    response = client.get("/api/presets")
    assert response.status_code == 200
    data = response.json()
    assert data["counts"] == {
        "total": 351, "targets": 338, "sources": 13, "edm_clean_u": 70,
    }
    assert data["categories"]["legend_iem"] == 187
    assert len(data["presets"]) == 351
    assert any(
        preset["id"] == "edm_variations" and preset["price_cny"] == 3500
        for preset in data["presets"]
    )


def test_configuration_update_and_bypass_crossfade():
    original = server.engine.compiled.config
    try:
        response = client.post("/api/config", json={
            "target_id": "hd650", "intensity": 1.25, "volume": 1.5, "strict_loudness": False,
        })
        assert response.status_code == 200
        assert response.json()["config"]["target_id"] == "hd650"
        assert response.json()["config"]["intensity"] == 1.25
        assert response.json()["config"]["volume"] == 1.5
        assert response.json()["config"]["strict_loudness"] is False
        assert client.post("/api/config", json={"volume": 1.51}).status_code == 422
        response = client.post("/api/bypass")
        assert response.status_code == 200
        assert response.json()["config"]["bypass"] is True
        assert response.json()["graph"]["filter_count"] == 0
    finally:
        server.engine.configure(original)


def test_autoeq_local_search_and_invalid_import():
    response = client.get("/api/autoeq/search", params={"q": "Sennheiser HD 800 S"})
    assert response.status_code == 200
    assert response.json()["results"][0]["name"] == "Sennheiser HD 800 S"
    response = client.post("/api/autoeq/import", json={"name": "bad", "text": "not EQ"})
    assert response.status_code == 400


def test_custom_museum_import_persists_to_json(tmp_path):
    from autoeq_fetcher import import_preset

    path = tmp_path / "custom_presets.json"
    real_text = server.library.get("ex1000")["text"]
    with patch("autoeq_fetcher.CUSTOM_PATH", path):
        item = import_preset("Test Custom IEM", real_text)
    saved = json.loads(path.read_text())["presets"]
    assert saved == [item]
    assert item["category"] == "custom"
    assert item["role"] == "target"
    assert item["sha256"]


def test_external_source_peq_normalization_and_persistence(tmp_path):
    from autoeq_fetcher import import_source, normalize_peq_text
    from dsp_engine import PresetLibrary, parse_autoeq

    path = tmp_path / "custom_sources.json"
    text = normalize_peq_text("PK, 1000, 2.5, 1.1\nLSC 100 3.0 0.7\n")
    assert len(parse_autoeq(text).filters) == 2
    with patch("autoeq_fetcher.CUSTOM_SOURCES_PATH", path):
        item = import_source("External Source", text, "sealed_iem")
    assert json.loads(path.read_text())["presets"] == [item]
    assert item["source_type"] == "sealed_iem"
    assert PresetLibrary(tmp_path).get(item["id"])["name"] == "External Source"


def test_websocket_analyzer_payload():
    with client.websocket_connect("/ws/analyzer") as websocket:
        data = websocket.receive_json()
    assert len(data["spectrum"]) == 96
    assert len(data["meter"]["peak"]) == 2
    assert "short_term_lufs" in data["meter"]
    assert "loudness_comp_db" in data["meter"]
    assert "limiter_active" in data["meter"]
    assert "running" in data["stream"]


def test_stream_start_and_stability_mode_are_forwarded():
    with patch.object(server.audio, "start", return_value={"running": True}) as start:
        response = client.post("/api/stream/start", json={
            "input_name": "BlackHole 2ch", "output_name": "AirPods 4",
            "blocksize": 2048, "stability_mode": True,
        })
        assert response.status_code == 200
        assert start.call_args.args[-1] is True
    with patch.object(server.audio, "set_stability_mode", return_value={"stability_mode": True}) as stability:
        response = client.post("/api/stream/stability", json={"enabled": True})
        assert response.status_code == 200
        stability.assert_called_once_with(True)


def test_abx_blind_session_and_statistical_result():
    original = server.engine.compiled.config
    a = asdict(original)
    a.update({"bypass": True, "strict_loudness": False, "volume": 0.2})
    b = asdict(original)
    b.update({"bypass": False, "target_id": "hd800s", "player": "tube", "strict_loudness": False, "volume": 1.5})
    try:
        response = client.post("/api/abx/start", json={"a": a, "b": b, "rounds": 10})
        assert response.status_code == 200
        assert "mapping" not in response.json()
        assert server.abx_session is not None
        assert server.abx_session.a.strict_loudness is True
        assert server.abx_session.b.strict_loudness is True
        assert server.abx_session.a.volume == original.volume
        assert server.abx_session.b.volume == original.volume
        assert client.post("/api/config", json={"volume": 0.5}).status_code == 409
        for _ in range(10):
            listening = client.post("/api/abx/listen", json={"slot": "X"})
            assert listening.status_code == 200
            assert "x_label" not in listening.json()
            result = client.post("/api/abx/answer", json={"guess": "A"}).json()
        assert result["active"] is False
        assert result["rounds"] == 10
        assert 0 <= result["p_value"] <= 1
        assert server.abx_session is None
    finally:
        if server.abx_session is not None:
            client.post("/api/abx/cancel")
        server.engine.configure(original)


def test_user_state_round_trip_and_restart_config(tmp_path):
    path = tmp_path / "user_state.json"
    original = server.public_user_state()
    payload = {
        "input_device_name": "BlackHole 2ch", "output_device_name": " unplugged headphone ",
        "buffer_size": 1024, "master_volume": 0.73,
        "source_preset": "zero2_source", "source_correction_enabled": True,
        "bass_protection_enabled": False, "bass_protection_limit_db": 6.0,
        "target_preset": "ie800s", "target_coloring_enabled": True,
        "intensity": 0.9, "crossfeed_mode": "light", "player_character": "tube",
        "player_amount": 0.42, "equal_loudness_lock": False,
        "bluetooth_stable_mode": True, "active_category": "favorites",
        "favorites": ["ie800s", "oriolus_mk2"],
        "device_bindings": {"BlackHole 2ch": "zero2_source"},
        "low_safety_overrides": {"BlackHole 2ch|zero2_source": False},
    }
    try:
        with patch.object(server, "USER_STATE_PATH", path):
            response = client.post("/api/user-state", json=payload)
            assert response.status_code == 200
            assert response.json()["user_state"]["favorites"] == payload["favorites"]
            on_disk = json.loads(path.read_text(encoding="utf-8"))
            assert on_disk["master_volume"] == 0.73
            assert "bypass" not in on_disk
            restored = server.load_user_state()
            config = server.config_from_user_state(restored)
            assert restored["buffer_size"] == 1024
            assert restored["active_category"] == "favorites"
            assert config.source_id == "zero2_source"
            assert config.target_id == "ie800s"
            assert config.volume == 0.73
            assert config.low_safety is False
            assert config.low_cap_db == 6.0
            assert config.player == "tube"
            assert config.strict_loudness is False
            assert config.bypass is False
    finally:
        server.user_state.clear()
        server.user_state.update(original)


def test_user_guide_and_merged_peq_export():
    guide = client.get("/api/user-guide")
    assert guide.status_code == 200
    assert "AuraSim Pro 完整使用说明书" in guide.text
    original = server.engine.compiled.config
    try:
        response = client.post("/api/config", json={
            "source_id": "zero2_source", "target_id": "oriolus_mk2",
            "intensity": 0.9, "low_safety": False,
        })
        assert response.status_code == 200
        exported = client.get("/api/export/peq")
        assert exported.status_code == 200
        assert "Preamp:" in exported.text
        assert "Filter 1: ON" in exported.text
        assert "Source: 7Hz x Crinacle Zero 2" in exported.text
        assert "Target: Oriolus Mk2" in exported.text
        assert "attachment" in exported.headers["content-disposition"]
    finally:
        server.engine.configure(original)
