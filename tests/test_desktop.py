from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from desktop_app import DesktopRuntime, URL


def test_native_window_configuration():
    runtime = DesktopRuntime()
    window = MagicMock()
    with patch("webview.create_window", return_value=window) as create, patch("webview.start") as start:
        runtime.run_native_window()
    assert create.call_args.kwargs["title"] == "AuraSim Pro"
    assert create.call_args.kwargs["url"] == URL
    assert create.call_args.kwargs["width"] == 1180
    assert create.call_args.kwargs["height"] == 780
    start.assert_called_once_with(debug=False)


def test_cleanup_stops_audio_server_and_browser_exactly_once():
    runtime = DesktopRuntime()
    runtime.api = SimpleNamespace(audio=MagicMock())
    runtime.server = SimpleNamespace(should_exit=False)
    runtime.server_thread = MagicMock()
    runtime.server_thread.is_alive.return_value = True
    browser = MagicMock()
    browser.poll.return_value = None
    runtime.browser_process = browser

    runtime.cleanup()
    runtime.cleanup()

    runtime.api.audio.stop.assert_called_once_with()
    assert runtime.server.should_exit is True
    runtime.server_thread.join.assert_called_once_with(timeout=5)
    browser.terminate.assert_called_once_with()


def test_browser_fallback_uses_app_mode_and_dedicated_profile():
    runtime = DesktopRuntime()
    process = MagicMock()
    process.wait.return_value = 0
    with patch("desktop_app.Path.exists", return_value=True), \
         patch("desktop_app.Path.mkdir"), \
         patch("desktop_app.subprocess.Popen", return_value=process) as popen:
        runtime.run_browser_fallback()
    arguments = popen.call_args.args[0]
    assert f"--app={URL}" in arguments
    assert "--window-size=1180,780" in arguments
    assert any(arg.startswith("--user-data-dir=") for arg in arguments)
    process.wait.assert_called_once_with()
