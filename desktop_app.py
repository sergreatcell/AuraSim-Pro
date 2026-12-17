"""AuraSim Pro native macOS desktop launcher.

Run with the project virtual environment. pywebview uses the system WebKit;
Chrome/Edge app mode is a fallback, so no Chromium runtime is bundled.
"""
from __future__ import annotations

import http.client
import json
import os
import signal
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

# The desktop shell owns its window; prevent FastAPI's browser auto-open hook.
os.environ["AURASIM_NO_BROWSER"] = "1"

HOST = "127.0.0.1"
PORT = 8765
URL = f"http://{HOST}:{PORT}"
PROJECT_DIR = Path(__file__).resolve().parent


class DesktopRuntime:
    def __init__(self) -> None:
        self.api: Any = None
        self.server: Any = None
        self.server_thread: threading.Thread | None = None
        self.browser_process: subprocess.Popen[bytes] | None = None
        self.native_window: Any = None
        self.owns_server = False
        self._cleanup_lock = threading.Lock()
        self._cleanup_done = threading.Event()
        self._cleaned = False

    @staticmethod
    def probe_backend(timeout: float = 0.8) -> bool:
        """Check readiness without trusting proxies or an unrelated open port."""
        connection = http.client.HTTPConnection(HOST, PORT, timeout=timeout)
        try:
            connection.request("GET", "/api/state")
            response = connection.getresponse()
            payload = json.loads(response.read().decode("utf-8"))
            if response.status == 200 and "config" in payload and "presets" in payload:
                return True
            raise RuntimeError(f"端口 {PORT} 已被非 AuraSim 服务占用，请先释放该端口")
        except (OSError, http.client.HTTPException, json.JSONDecodeError):
            return False
        finally:
            connection.close()

    def start_backend(self) -> None:
        if self.probe_backend():
            raise RuntimeError(
                "检测到 8765 端口已有 AuraSim 服务。为避免新旧进程冲突，本次未启动；"
                "请先关闭旧桌面客户端或终端 uvicorn 服务后重试"
            )
        import uvicorn
        import app as api_module

        self.api = api_module
        config = uvicorn.Config(
            api_module.app,
            host=HOST,
            port=PORT,
            log_level="info",
            access_log=False,
            timeout_graceful_shutdown=2,
        )
        self.server = uvicorn.Server(config)
        self.server_thread = threading.Thread(
            target=self.server.run,
            name="AuraSim-FastAPI",
            daemon=True,
        )
        self.owns_server = True
        self.server_thread.start()

    def wait_until_ready(self, timeout: float = 15.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if self.probe_backend():
                return
            if self.server_thread is not None and not self.server_thread.is_alive():
                raise RuntimeError("FastAPI 后台线程意外退出，请检查 8765 端口和终端日志")
            time.sleep(0.1)
        raise RuntimeError("等待 FastAPI 就绪超时")

    def stop_audio(self) -> None:
        if self.api is not None:
            self.api.audio.stop()

    def cleanup(self) -> None:
        """Idempotent close/Cmd+Q/signal cleanup shared by both shell modes."""
        with self._cleanup_lock:
            already_cleaning = self._cleaned
            self._cleaned = True
        if already_cleaning:
            self._cleanup_done.wait(timeout=6)
            return

        try:
            try:
                self.stop_audio()
            except Exception as exc:
                print(f"停止音频流时出现警告：{exc}", file=sys.stderr, flush=True)

            if self.server is not None:
                self.server.should_exit = True
            if self.server_thread is not None and self.server_thread.is_alive():
                self.server_thread.join(timeout=5)

            browser = self.browser_process
            if browser is not None and browser.poll() is None:
                browser.terminate()
                try:
                    browser.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    browser.kill()
                    browser.wait(timeout=2)
            print("AuraSim Pro 已完成音频与后台服务清理。", flush=True)
        finally:
            self._cleanup_done.set()

    def run_native_window(self) -> None:
        import webview

        self.native_window = webview.create_window(
            title="AuraSim Pro",
            url=URL,
            width=1180,
            height=780,
            min_size=(960, 640),
        )
        self.native_window.events.closed += self.cleanup
        webview.start(debug=False)

    def run_browser_fallback(self) -> None:
        candidates = [
            Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            Path.home() / "Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
            Path.home() / "Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
        if os.name == "nt":
            for variable in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
                base = os.environ.get(variable)
                if base:
                    candidates.extend([
                        Path(base) / "Google/Chrome/Application/chrome.exe",
                        Path(base) / "Microsoft/Edge/Application/msedge.exe",
                    ])
        else:
            for command in ("google-chrome", "chromium", "microsoft-edge", "microsoft-edge-stable"):
                executable_path = shutil.which(command)
                if executable_path:
                    candidates.append(Path(executable_path))
        executable = next((path for path in candidates if path.exists()), None)
        if executable is None:
            raise RuntimeError("pywebview 不可用，且未找到 Chrome 或 Edge，无法启动独立窗口")

        if sys.platform == "darwin":
            profile = Path.home() / "Library/Application Support/AuraSim Pro/BrowserProfile"
        elif os.name == "nt":
            profile = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "AuraSim Pro/BrowserProfile"
        else:
            profile = Path(os.environ.get("XDG_CACHE_HOME", Path.home() / ".cache")) / "aurasim-pro/browser-profile"
        profile.mkdir(parents=True, exist_ok=True)
        self.browser_process = subprocess.Popen(
            [
                str(executable),
                f"--app={URL}",
                f"--user-data-dir={profile}",
                "--window-size=1180,780",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-session-crashed-bubble",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        print(f"已降级为 {executable.parent.parent.parent.name} 独立窗口模式。", flush=True)
        self.browser_process.wait()

    def run_window(self) -> None:
        try:
            self.run_native_window()
        except Exception as exc:
            if self._cleaned:
                return
            print(f"pywebview 启动失败（{exc}），正在尝试 Chrome/Edge 降级。", file=sys.stderr, flush=True)
            if self.native_window is not None:
                try:
                    self.native_window.destroy()
                except Exception:
                    pass
            self.run_browser_fallback()


def main() -> int:
    runtime = DesktopRuntime()

    def handle_signal(signum: int, _frame: Any) -> None:
        runtime.cleanup()
        raise SystemExit(128 + signum)

    signal.signal(signal.SIGINT, handle_signal)
    signal.signal(signal.SIGTERM, handle_signal)
    try:
        runtime.start_backend()
        runtime.wait_until_ready()
        runtime.run_window()
        return 0
    finally:
        runtime.cleanup()


if __name__ == "__main__":
    exit_code = 0
    try:
        exit_code = main()
    except SystemExit as exc:
        exit_code = int(exc.code or 0)
    except Exception as error:
        print(f"AuraSim Pro 启动失败：{error}", file=sys.stderr, flush=True)
        exit_code = 1
    finally:
        # Do not leave daemon audio/server threads or native helper callbacks
        # behind after either shell closes. Buffers are flushed explicitly.
        sys.stdout.flush()
        sys.stderr.flush()
        os._exit(exit_code)
