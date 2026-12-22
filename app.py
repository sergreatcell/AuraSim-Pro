"""AuraSim Pro local FastAPI control and telemetry server."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import random
import threading
import webbrowser
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

from audio_stream import AudioBusyError, AudioManager, platform_audio_hint
from autoeq_fetcher import (
    DATA_DIR,
    ROOT,
    download_text,
    fetch_index,
    import_preset,
    import_source,
    preset_by_name,
    search_index,
)
from dsp_engine import (
    EngineConfig,
    PresetLibrary,
    RealtimeEngine,
    abx_p_value,
    limit_low_frequency_boost,
    parse_autoeq,
)


class ConfigPayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str = "airpods4_anc"
    target_id: str = "hd800s"
    source_enabled: bool = True
    target_enabled: bool = True
    intensity: float = Field(1.0, ge=0, le=1.5)
    low_safety: bool = True
    low_cap_db: float = Field(8.0, ge=0, le=12)
    bypass: bool = False
    crossfeed: Literal["off", "light", "medium"] = "off"
    player: Literal["transparent", "tube", "analog", "nos"] = "transparent"
    player_amount: float = Field(0.35, ge=0, le=1)
    volume: float = Field(0.8, ge=0, le=1.5)
    strict_loudness: bool = True


class ConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    source_id: str | None = None
    target_id: str | None = None
    source_enabled: bool | None = None
    target_enabled: bool | None = None
    intensity: float | None = Field(None, ge=0, le=1.5)
    low_safety: bool | None = None
    low_cap_db: float | None = Field(None, ge=0, le=12)
    bypass: bool | None = None
    crossfeed: Literal["off", "light", "medium"] | None = None
    player: Literal["transparent", "tube", "analog", "nos"] | None = None
    player_amount: float | None = Field(None, ge=0, le=1)
    volume: float | None = Field(None, ge=0, le=1.5)
    strict_loudness: bool | None = None


class StreamStart(BaseModel):
    input_device: int | None = None
    output_device: int | None = None
    input_name: str | None = None
    output_name: str | None = None
    blocksize: Literal[512, 1024, 2048] = 2048
    stability_mode: bool = False


class StabilityUpdate(BaseModel):
    enabled: bool


class UserStateUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    input_device_name: str | None = None
    output_device_name: str | None = None
    buffer_size: Literal[512, 1024, 2048] | None = None
    master_volume: float | None = Field(None, ge=0, le=1.5)
    source_preset: str | None = None
    source_correction_enabled: bool | None = None
    bass_protection_enabled: bool | None = None
    bass_protection_limit_db: float | None = Field(None, ge=0, le=12)
    target_preset: str | None = None
    target_coloring_enabled: bool | None = None
    intensity: float | None = Field(None, ge=0, le=1.5)
    crossfeed_mode: Literal["off", "light", "medium"] | None = None
    player_character: Literal["transparent", "tube", "analog", "nos"] | None = None
    player_amount: float | None = Field(None, ge=0, le=1)
    equal_loudness_lock: bool | None = None
    bluetooth_stable_mode: bool | None = None
    active_category: str | None = None
    favorites: list[str] | None = None
    device_bindings: dict[str, str] | None = None
    low_safety_overrides: dict[str, bool] | None = None


class DownloadRequest(BaseModel):
    name: str
    role: Literal["source", "target"] = "target"
    source_type: str = "unknown"


class ImportRequest(BaseModel):
    name: str
    text: str
    role: Literal["source", "target"] = "target"
    source_type: str = "unknown"


class ABXStart(BaseModel):
    a: ConfigPayload
    b: ConfigPayload
    rounds: int = Field(10, ge=10, le=10)


class ABXSlot(BaseModel):
    slot: Literal["A", "B", "X"]


class ABXAnswer(BaseModel):
    guess: Literal["A", "B"]


@dataclass
class ABXSession:
    a: EngineConfig
    b: EngineConfig
    base: EngineConfig
    rounds: int = 10
    round: int = 1
    correct: int = 0
    mapping: dict[str, str] = field(default_factory=dict)
    x_label: str = "A"
    answers: list[dict[str, Any]] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.new_trial()

    def new_trial(self) -> None:
        labels = ["A", "B"]
        random.SystemRandom().shuffle(labels)
        self.mapping = {label: config_name for label, config_name in zip(labels, ("a", "b"))}
        self.x_label = random.SystemRandom().choice(["A", "B"])

    def config_for(self, slot: str) -> EngineConfig:
        config_name = self.mapping.get(slot) if slot != "X" else self.mapping[self.x_label]
        return self.a if config_name == "a" else self.b

    def public(self) -> dict[str, Any]:
        return {"active": True, "round": self.round, "rounds": self.rounds, "answered": len(self.answers)}


USER_STATE_PATH = DATA_DIR / "user_state.json"
USER_STATE_LOCK = threading.RLock()
DEFAULT_USER_STATE: dict[str, Any] = {
    "input_device_name": None,
    "output_device_name": None,
    "buffer_size": 2048,
    "master_volume": 0.8,
    "source_preset": "airpods4_anc",
    "source_correction_enabled": True,
    "bass_protection_enabled": True,
    "bass_protection_limit_db": 8.0,
    "target_preset": "hd800s",
    "target_coloring_enabled": True,
    "intensity": 1.0,
    "crossfeed_mode": "off",
    "player_character": "transparent",
    "player_amount": 0.35,
    "equal_loudness_lock": True,
    "bluetooth_stable_mode": False,
    "active_category": "all",
    "favorites": [],
    "device_bindings": {},
    "low_safety_overrides": {},
}


def load_user_state() -> dict[str, Any]:
    state = dict(DEFAULT_USER_STATE)
    if not USER_STATE_PATH.exists():
        return state
    try:
        payload = json.loads(USER_STATE_PATH.read_text(encoding="utf-8"))
        validated = UserStateUpdate(**payload).model_dump(exclude_none=True)
        state.update(validated)
    except (OSError, ValueError, TypeError, json.JSONDecodeError):
        # 损坏或旧版配置不应阻止客户端启动。
        return dict(DEFAULT_USER_STATE)
    return state


def public_user_state() -> dict[str, Any]:
    with USER_STATE_LOCK:
        return json.loads(json.dumps(user_state, ensure_ascii=False))


def save_user_state(patch: dict[str, Any] | None = None) -> dict[str, Any]:
    with USER_STATE_LOCK:
        if patch:
            user_state.update(patch)
        USER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        USER_STATE_PATH.write_text(
            json.dumps(user_state, ensure_ascii=False, indent=2), encoding="utf-8",
        )
        return public_user_state()


def config_from_user_state(state: dict[str, Any]) -> EngineConfig:
    source_id = state["source_preset"]
    target_id = state["target_preset"]
    if library.presets.get(source_id, {}).get("role") != "source":
        source_id = DEFAULT_USER_STATE["source_preset"]
    if library.presets.get(target_id, {}).get("role") != "target":
        target_id = DEFAULT_USER_STATE["target_preset"]
    try:
        return EngineConfig(
            source_id=source_id,
            target_id=target_id,
            source_enabled=state["source_correction_enabled"],
            target_enabled=state["target_coloring_enabled"],
            intensity=state["intensity"],
            low_safety=state["bass_protection_enabled"],
            low_cap_db=state["bass_protection_limit_db"],
            bypass=False,
            crossfeed=state["crossfeed_mode"],
            player=state["player_character"],
            player_amount=state["player_amount"],
            volume=state["master_volume"],
            strict_loudness=state["equal_loudness_lock"],
        ).normalized()
    except (TypeError, ValueError):
        return EngineConfig()


def sync_config_memory(config: EngineConfig) -> None:
    with USER_STATE_LOCK:
        user_state.update({
            "master_volume": config.volume,
            "source_preset": config.source_id,
            "source_correction_enabled": config.source_enabled,
            "bass_protection_enabled": config.low_safety,
            "bass_protection_limit_db": config.low_cap_db,
            "target_preset": config.target_id,
            "target_coloring_enabled": config.target_enabled,
            "intensity": config.intensity,
            "crossfeed_mode": config.crossfeed,
            "player_character": config.player,
            "player_amount": config.player_amount,
            "equal_loudness_lock": config.strict_loudness,
        })


app = FastAPI(title="AuraSim Pro", version="1.0.0", docs_url="/api/docs")
library = PresetLibrary(DATA_DIR)
user_state = load_user_state()
engine = RealtimeEngine(library, config_from_user_state(user_state))
audio = AudioManager(engine)
audio.blocksize = user_state["buffer_size"]
abx_lock = threading.RLock()
abx_session: ABXSession | None = None
app.mount("/static", StaticFiles(directory=ROOT / "static"), name="static")


def make_config(payload: ConfigPayload | dict[str, Any]) -> EngineConfig:
    values = payload.model_dump() if isinstance(payload, ConfigPayload) else payload
    return EngineConfig(**values).normalized()


def state_payload() -> dict[str, Any]:
    preferred = audio.preferred_devices()
    devices = audio.devices()

    def remembered_device(kind: str) -> int | None:
        name = user_state.get(f"{kind}_device_name")
        capacity = "max_input_channels" if kind == "input" else "max_output_channels"
        device = next((d for d in devices if d["name"] == name and d[capacity] >= 2), None)
        return int(device["id"]) if device is not None else None

    selected_input = audio.input_device
    if selected_input is None:
        selected_input = remembered_device("input")
    if selected_input is None:
        selected_input = preferred["input"]
    selected_output = audio.output_device
    if selected_output is None:
        selected_output = remembered_device("output")
    if selected_output is None:
        selected_output = preferred["output"]
    blind = abx_session is not None
    return {
        "config": asdict(abx_session.base if blind else engine.compiled.config),
        "stream": audio.status(),
        "devices": devices,
        "preferred": preferred,
        "selected": {"input": selected_input, "output": selected_output},
        "presets": library.list(),
        "autoeq_count": len(fetch_index()),
        "platform_hint": platform_audio_hint(),
        "graph": None if blind else engine.compiled.graph_payload(),
        "abx": abx_session.public() if blind else {"active": False},
        "user_state": public_user_state(),
    }


@app.on_event("startup")
def startup() -> None:
    if os.environ.get("AURASIM_NO_BROWSER") != "1":
        timer = threading.Timer(0.8, lambda: webbrowser.open("http://127.0.0.1:8765"))
        timer.daemon = True
        timer.start()


@app.on_event("shutdown")
def shutdown() -> None:
    save_user_state()
    if audio.running:
        audio.stop()


@app.get("/", include_in_schema=False)
def index() -> FileResponse:
    return FileResponse(ROOT / "static" / "index.html")


@app.get("/api/user-guide", include_in_schema=False)
def user_guide() -> PlainTextResponse:
    return PlainTextResponse(
        (ROOT / "USER_GUIDE.md").read_text(encoding="utf-8"),
        media_type="text/markdown; charset=utf-8",
    )


@app.get("/api/state")
def get_state() -> dict[str, Any]:
    try:
        return state_payload()
    except Exception as exc:
        raise HTTPException(503, f"音频设备枚举失败：{exc}") from exc


@app.post("/api/user-state")
def update_user_state(update: UserStateUpdate) -> dict[str, Any]:
    patch = update.model_dump(exclude_none=True)
    return {"user_state": save_user_state(patch)}


@app.get("/api/presets")
def get_presets() -> dict[str, Any]:
    presets = library.list()
    targets = [preset for preset in presets if preset.get("role") == "target"]
    sources = [preset for preset in presets if preset.get("role") == "source"]
    categories: dict[str, int] = {}
    for preset in targets:
        category = preset.get("category", "unknown")
        categories[category] = categories.get(category, 0) + 1
    return {
        "count": len(presets),
        "counts": {
            "total": len(presets),
            "targets": len(targets),
            "sources": len(sources),
            "edm_clean_u": sum(
                "edm_clean_u" in preset.get("tags", []) for preset in targets
            ),
        },
        "categories": categories,
        "presets": presets,
    }


@app.get("/api/devices")
def get_devices() -> dict[str, Any]:
    try:
        return {"devices": audio.devices(), "preferred": audio.preferred_devices()}
    except Exception as exc:
        raise HTTPException(503, str(exc)) from exc


async def audio_with_timeout(operation: Any, *args: Any, **kwargs: Any) -> dict[str, Any]:
    """Run blocking PortAudio work off the event loop, with a five-second guard."""
    try:
        return await asyncio.wait_for(asyncio.to_thread(operation, *args, **kwargs), timeout=5)
    except asyncio.TimeoutError as exc:
        reason = "操作超过 5 秒，旧会话已失效。请检查蓝牙连接后点击刷新/重置引擎"
        await asyncio.to_thread(audio.interrupt, reason)
        raise HTTPException(504, reason) from exc


@app.post("/api/stream/start")
@app.post("/api/start")
async def start_stream(request: StreamStart) -> dict[str, Any]:
    try:
        status = await audio_with_timeout(
            audio.start,
            request.input_device,
            request.output_device,
            request.blocksize,
            request.input_name,
            request.output_name,
            request.stability_mode,
        )
        save_user_state({
            "input_device_name": status.get("input_name", request.input_name),
            "output_device_name": status.get("output_name", request.output_name),
            "buffer_size": request.blocksize,
            "bluetooth_stable_mode": status.get("stability_mode", request.stability_mode),
        })
        return status
    except AudioBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/stream/stability")
async def set_stream_stability(request: StabilityUpdate) -> dict[str, Any]:
    try:
        status = await audio_with_timeout(audio.set_stability_mode, request.enabled)
        save_user_state({"bluetooth_stable_mode": status["stability_mode"]})
        return status
    except AudioBusyError as exc:
        raise HTTPException(409, str(exc)) from exc
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/stream/stop")
@app.post("/api/stop")
async def stop_stream() -> dict[str, Any]:
    try:
        return await audio_with_timeout(audio.stop)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, f"停止音频流失败：{exc}") from exc


@app.post("/api/devices/refresh")
async def refresh_audio_devices() -> dict[str, Any]:
    try:
        return await audio_with_timeout(audio.force_reset)
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(500, str(exc)) from exc


@app.get("/api/diagnostics")
def get_diagnostics() -> dict[str, Any]:
    return audio.diagnostics()


@app.post("/api/diagnostics/clear")
def clear_diagnostics() -> dict[str, Any]:
    audio.clear_diagnostics()
    return audio.diagnostics()


def merged_peq_text() -> str:
    """Export the active source/target filters without touching the DSP engine."""
    compiled = engine.compiled
    config = compiled.config
    specs = []
    active = not config.bypass
    source_preset = library.get(config.source_id)
    target_preset = library.get(config.target_id)
    if active and config.source_enabled and not source_preset.get("neutral"):
        specs.extend(parse_autoeq(source_preset["text"]).filters)
    if active and config.target_enabled and not target_preset.get("neutral"):
        specs.extend(
            replace(spec, gain_db=-spec.gain_db * config.intensity)
            for spec in parse_autoeq(target_preset["text"]).filters
        )
    if active and config.low_safety:
        specs, _ = limit_low_frequency_boost(specs, compiled.sample_rate, config.low_cap_db)
    lines = [
        "# AuraSim Pro merged source calibration + target simulation",
        f"# Source: {source_preset['name']} | Target: {target_preset['name']}",
        "# Crossfeed and nonlinear player character are not representable as PEQ.",
        f"Preamp: {compiled.gain_db:.2f} dB",
    ]
    for spec in specs:
        if abs(spec.gain_db) <= 1e-8:
            continue
        lines.append(
            f"Filter {len(lines) - 3}: ON {spec.kind} Fc {spec.fc:g} Hz "
            f"Gain {spec.gain_db:.2f} dB Q {spec.q:.6g}"
        )
    return "\n".join(lines) + "\n"


@app.get("/api/export/peq")
def export_peq() -> PlainTextResponse:
    return PlainTextResponse(
        merged_peq_text(),
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="AuraSim-Pro-merged-ParametricEQ.txt"'},
    )


@app.post("/api/config")
def update_config(update: ConfigUpdate) -> dict[str, Any]:
    if abx_session is not None:
        raise HTTPException(409, "ABX 进行中，配置已锁定以防泄底")
    values = asdict(engine.compiled.config)
    values.update(update.model_dump(exclude_none=True))
    try:
        compiled = engine.configure(EngineConfig(**values))
    except (KeyError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc
    sync_config_memory(compiled.config)
    return {"config": asdict(compiled.config), "graph": compiled.graph_payload()}


@app.post("/api/bypass")
def toggle_bypass() -> dict[str, Any]:
    if abx_session is not None:
        raise HTTPException(409, "ABX 中请使用 A/B/X 盲切")
    config = engine.compiled.config
    config.bypass = not config.bypass
    compiled = engine.configure(config)
    return {"config": asdict(compiled.config), "graph": compiled.graph_payload()}


@app.get("/api/autoeq/search")
def autoeq_search(q: str, limit: int = 30) -> dict[str, Any]:
    try:
        return {"results": search_index(q, limit), "total_cached": len(fetch_index())}
    except Exception as exc:
        raise HTTPException(503, f"AutoEq 索引不可用：{exc}") from exc


@app.post("/api/autoeq/refresh")
def autoeq_refresh() -> dict[str, Any]:
    try:
        entries = fetch_index(refresh=True)
        return {"count": len(entries)}
    except Exception as exc:
        raise HTTPException(503, f"刷新失败，请检查代理或手动导入：{exc}") from exc


@app.post("/api/autoeq/download")
def autoeq_download(request: DownloadRequest) -> dict[str, Any]:
    try:
        entry = preset_by_name(request.name)
        text = download_text(entry["url"])
        cache_dir = DATA_DIR / "downloads"
        cache_dir.mkdir(exist_ok=True)
        digest = hashlib.sha256(text.encode()).hexdigest()[:16]
        (cache_dir / f"{digest}.txt").write_text(text, encoding="utf-8")
        preset = import_source(entry["name"], text, request.source_type) if request.role == "source" else import_preset(entry["name"], text, request.role)
        preset["source_url"] = entry["url"]
        library.reload()
        return {"preset": {k: v for k, v in preset.items() if k != "text"}}
    except Exception as exc:
        raise HTTPException(400, f"下载失败：{exc}") from exc


@app.post("/api/autoeq/import")
def autoeq_import(request: ImportRequest) -> dict[str, Any]:
    try:
        preset = import_source(request.name, request.text, request.source_type) if request.role == "source" else import_preset(request.name, request.text, request.role)
        library.reload()
        return {"preset": {k: v for k, v in preset.items() if k != "text"}}
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc


@app.post("/api/abx/start")
def abx_start(request: ABXStart) -> dict[str, Any]:
    global abx_session
    with abx_lock:
        base = engine.compiled.config
        if abx_session is not None:
            base = abx_session.base
        a, b = make_config(request.a), make_config(request.b)
        a.strict_loudness = b.strict_loudness = True
        a.volume = b.volume = base.volume
        abx_session = ABXSession(a, b, base, rounds=request.rounds)
        engine.configure(abx_session.config_for("A"))
        return abx_session.public()


@app.post("/api/abx/listen")
def abx_listen(request: ABXSlot) -> dict[str, Any]:
    if abx_session is None:
        raise HTTPException(409, "ABX 尚未开始")
    with abx_lock:
        engine.configure(abx_session.config_for(request.slot))
        return abx_session.public() | {"listening": request.slot}


@app.post("/api/abx/answer")
def abx_answer(request: ABXAnswer) -> dict[str, Any]:
    global abx_session
    if abx_session is None:
        raise HTTPException(409, "ABX 尚未开始")
    with abx_lock:
        session = abx_session
        is_correct = request.guess == session.x_label
        session.correct += int(is_correct)
        session.answers.append({"round": session.round, "correct": is_correct})
        if session.round >= session.rounds:
            result = {
                "active": False,
                "correct": session.correct,
                "rounds": session.rounds,
                "p_value": abx_p_value(session.correct, session.rounds),
                "significant": abx_p_value(session.correct, session.rounds) < 0.05,
            }
            engine.configure(session.base)
            abx_session = None
            return result
        session.round += 1
        session.new_trial()
        engine.configure(session.config_for("A"))
        return session.public()


@app.post("/api/abx/cancel")
def abx_cancel() -> dict[str, Any]:
    global abx_session
    with abx_lock:
        if abx_session is not None:
            engine.configure(abx_session.base)
            abx_session = None
        return {"active": False}


@app.websocket("/ws/analyzer")
async def analyzer(websocket: WebSocket) -> None:
    await websocket.accept()
    try:
        while True:
            await websocket.send_json(audio.telemetry())
            await asyncio.sleep(1 / 18)
    except (WebSocketDisconnect, RuntimeError):
        return
