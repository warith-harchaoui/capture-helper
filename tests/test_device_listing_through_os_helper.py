"""
Device listings run through ``osh.system``, quietly, with their timeout.

ffmpeg's ``-list_devices`` and ``pactl`` used ``subprocess.run(text=True)``,
which decodes with the locale code page: on Windows an accented dshow name
came back garbled, then went back into ``-i audio="..."``. ``osh.system``
reads UTF-8 as UTF-8 and other output in the ANSI code page.

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

from capture_helper import sources


def test_ffmpeg_listing_joins_stderr_then_stdout(monkeypatch) -> None:
    """The listing reads stderr first, keeps the timeout and stays out of the log."""
    calls: list[dict] = []

    def fake_system(cmd, **kwargs):
        calls.append({"cmd": list(cmd), **kwargs})
        return {"out": "on stdout", "err": '[dshow] "Micro (Réalité)" (audio)', "code": 1}

    monkeypatch.setattr(sources.osh, "which", lambda name: name)
    monkeypatch.setattr(sources.osh, "system", fake_system)
    text = sources._run_ffmpeg_list_devices("dshow")
    assert text == '[dshow] "Micro (Réalité)" (audio)\non stdout'
    (call,) = calls
    assert call["cmd"][-2:] == ["-i", ""]
    assert call["timeout"] == 10
    assert call["check_exitcode"] is False
    assert call["log"] is False


def test_pactl_sources_skip_monitors(monkeypatch) -> None:
    """``pactl list short sources`` gives microphones, monitors left out."""
    listing = "0\talsa_input.usb-mic\tmodule\n1\talsa_output.hdmi.monitor\tmodule\n"
    monkeypatch.setattr(sources.osh, "which", lambda name: name if name == "pactl" else None)
    monkeypatch.setattr("glob.glob", lambda pattern: [])  # no /dev/video* camera
    monkeypatch.setattr(
        sources.osh, "system", lambda cmd, **kw: {"out": listing, "err": "", "code": 0}
    )
    mics = [s for s in sources._list_linux_devices() if s["kind"] == "microphone"]
    assert [m["name"] for m in mics] == ["alsa_input.usb-mic"]
