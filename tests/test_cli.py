"""
Smoke tests for the command line — one door now, built with click.

These exercise the CLI *parsing* layer without touching real capture
devices: the goal is to catch regressions in the entry point (flag
names, subcommand names, dispatch wiring) without pulling in ffmpeg or
the OS permission stack.

There used to be two CLIs — argparse plus an optional click twin — with
most scenarios written twice so the pair could be checked for drift. The
twin is the only CLI now, so each scenario is asserted once. The three
cases that existed *only* on the argparse side (raw-PCM `stream-mic`, its
exit-2 path, and the scene save/validate round-trip) were carried over
rather than dropped: they were the real coverage, not the duplication.

Usage Example
-------------
>>> #   pytest tests/test_cli.py

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import json
import sys

import pytest
from click.testing import CliRunner

from capture_helper import cli as cli_mod

# Every verb the CLI must expose. Kept as a module-level constant so one
# quietly disappearing fails here rather than in a user's shell.
SUBCOMMANDS = [
    "list-sources",
    "pick-source",
    "input-args",
    "capture-camera",
    "capture-mic",
    "stream-mic",
    "scene-auto",
    "scene-validate",
    "scene-show",
]


def test_group_has_expected_subcommands():
    """The click group exposes every verb the library promises."""
    assert set(SUBCOMMANDS).issubset(set(cli_mod.cli.commands.keys()))


def test_help_exits_zero():
    """``capture-helper --help`` exits 0 and names itself."""
    result = CliRunner().invoke(cli_mod.cli, ["--help"])
    assert result.exit_code == 0
    assert "capture helper" in result.output.lower()


@pytest.mark.parametrize("sub", SUBCOMMANDS)
def test_subcommand_help_exits_zero(sub):
    """Every subcommand's ``--help`` exits 0 — no wiring bug."""
    result = CliRunner().invoke(cli_mod.cli, [sub, "--help"])
    assert result.exit_code == 0


def test_list_sources_runs_and_emits_json():
    """``capture-helper list-sources`` emits a JSON array."""
    result = CliRunner().invoke(cli_mod.cli, ["list-sources"])
    assert result.exit_code == 0
    assert isinstance(json.loads(result.output)["data"], list)


def test_main_library_error_prints_clean_message_not_traceback(monkeypatch, capsys):
    """A library ``ValueError`` becomes one stderr line + exit 1, not a traceback.

    Drives ``main()`` rather than ``cli`` through ``CliRunner``, because
    ``main()`` is the wrapper that does the translating — the console script
    used to point at the bare ``cli`` group, which has no such handling.
    """

    def _raise(*_a, **_kw):
        raise ValueError("No camera devices available")

    monkeypatch.setattr(cli_mod, "pick_source", _raise)
    monkeypatch.setattr(sys, "argv", ["capture-helper", "pick-source", "--kind", "camera"])
    with pytest.raises(SystemExit) as excinfo:
        cli_mod.main()
    assert excinfo.value.code == 1
    captured = capsys.readouterr()
    # One line, naming the exception type (lot 7.3 of the suite).
    assert captured.err.strip() == "Error: ValueError: No camera devices available"
    assert "Traceback" not in captured.err


# ---------------------------------------------------------------------------
# stream-mic — no real device: monkeypatch iter_mic_audio with a fake
# async generator and assert the raw PCM bytes on stdout match exactly.
# ---------------------------------------------------------------------------


def _fake_frames(pcm_arrays):
    """Build an async generator mimicking ``iter_mic_audio``'s frame shape."""

    async def _gen(*_args, **_kwargs):
        t = 0.0
        for pcm in pcm_arrays:
            yield {"t_abs_s": t, "pcm": pcm, "voiced": None}
            t += 0.02

    return _gen


def _run_argv(monkeypatch, argv):
    """Drive ``main()`` the way the console script does, and return its code.

    ``CliRunner`` captures stdout as text, which would corrupt the raw PCM
    these two tests assert on, so they go through ``main()`` with a patched
    ``sys.argv`` and read the real binary stream back with ``capsysbinary``.
    """
    monkeypatch.setattr(sys, "argv", ["capture-helper", *argv])
    try:
        cli_mod.main()
    except SystemExit as exc:  # click and the subcommands both exit this way
        return int(exc.code or 0)
    return 0


def test_stream_mic_writes_raw_pcm_to_stdout(monkeypatch, capsysbinary):
    """``stream-mic`` writes exactly the concatenated raw f32le bytes.

    No WAV header, no text interleaved on stdout — a consumer reads the pipe
    as a byte stream, so one stray print would corrupt the audio.
    """
    import numpy as np

    frames = [
        np.array([0.1, -0.2, 0.3], dtype=np.float32),
        np.array([0.4, 0.5], dtype=np.float32),
    ]
    monkeypatch.setattr(cli_mod, "iter_mic_audio", _fake_frames(frames))
    monkeypatch.setattr(cli_mod, "pick_source", lambda *a, **k: {"kind": "microphone", "index": 0})

    assert _run_argv(monkeypatch, ["stream-mic", "--seconds", "1"]) == 0
    out = capsysbinary.readouterr().out
    assert out == np.concatenate(frames).astype(np.float32).tobytes()


def test_stream_mic_dead_device_exits_1_with_one_error_line(monkeypatch, capsysbinary):
    """A microphone that delivers nothing raises in ``iter_mic_audio``: one ``Error:`` line, exit 1."""

    async def _dead(*_a, **_k):
        raise RuntimeError("ffmpeg exited before yielding a frame")
        yield  # pragma: no cover - makes this an async generator

    monkeypatch.setattr(cli_mod, "iter_mic_audio", _dead)
    monkeypatch.setattr(cli_mod, "pick_source", lambda *a, **k: {"kind": "microphone", "index": 0})

    assert _run_argv(monkeypatch, ["stream-mic", "--seconds", "1"]) == 1
    captured = capsysbinary.readouterr()
    assert captured.out == b""
    assert captured.err.decode().startswith("Error: RuntimeError: ffmpeg exited before yielding a frame")


@pytest.mark.parametrize("sub", ["capture-mic", "stream-mic"])
def test_no_mono_help_says_two_channels(sub):
    """``--no-mono`` pins two channels since 1.6.2; it does not keep the source's count."""
    result = CliRunner().invoke(cli_mod.cli, [sub, "--help"])
    text = " ".join(result.output.split())
    assert "preserve source channels" not in text
    assert "two channels" in text


# ---------------------------------------------------------------------------
# Scene subcommands — the artifact save / validate / show flow (hardware-free)
# ---------------------------------------------------------------------------


def test_scene_auto_and_validate_round_trip(tmp_path):
    """``scene-auto --output`` writes a file that ``scene-validate`` accepts."""
    runner = CliRunner()
    out = tmp_path / "auto.scene.json"
    # Auto-populate to a file (empty of sources on a headless CI runner).
    written = runner.invoke(cli_mod.cli, ["scene-auto", "--name", "ci", "--output", str(out)])
    assert written.exit_code == 0, written.output
    assert out.exists()
    # Validation of the just-written artifact must pass.
    checked = runner.invoke(cli_mod.cli, ["scene-validate", "--input", str(out)])
    assert checked.exit_code == 0, checked.output
    assert "valid scene" in checked.output


def test_scene_auto_emits_valid_json():
    """``scene-auto`` in stdout mode emits a well-formed scene."""
    result = CliRunner().invoke(cli_mod.cli, ["scene-auto", "--name", "ci"])
    assert result.exit_code == 0
    scene = json.loads(result.output)
    assert scene["name"] == "ci"
    assert isinstance(scene["sources"], list)


def test_png_frames_decode_to_the_captured_pixels():
    """``capture-camera`` writes PNG by default: raw bgr24 opened in no viewer."""
    import struct
    import zlib

    import numpy as np

    from capture_helper.cli import _png_bytes

    frame = np.zeros((2, 3, 3), np.uint8)
    frame[0, 0] = (255, 0, 0)  # blue, in B G R order
    frame[1, 2] = (0, 0, 255)  # red
    png = _png_bytes(frame)
    assert png[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", png[16:24])
    assert (width, height) == (3, 2)
    idat_len = struct.unpack(">I", png[33:37])[0]
    raw = zlib.decompress(png[41 : 41 + idat_len])
    rows = [raw[r * 10 + 1 : r * 10 + 10] for r in range(2)]  # skip each filter byte
    assert rows[0][:3] == bytes((0, 0, 255))  # blue comes out as RGB (0, 0, 255)
    assert rows[1][6:9] == bytes((255, 0, 0))


def test_no_match_names_the_shell_command(monkeypatch):
    """A shell user was told to "call list_sources('camera')", a Python call."""
    import pytest

    from capture_helper import sources

    one = {"kind": "camera", "name": "FaceTime HD Camera", "index": 0}
    monkeypatch.setattr(sources, "list_sources", lambda kind: [one])
    with pytest.raises(ValueError, match="capture-helper list-sources --kind camera"):
        sources.pick_source("camera", name_substring="no-such-device-xyz")


def test_macos_camera_without_fps_refuses_instead_of_hanging(monkeypatch):
    """avfoundation blocks forever without a frame rate; the call now says so."""
    import pytest

    from capture_helper import camera

    monkeypatch.setattr(camera.sys, "platform", "darwin")
    monkeypatch.setattr(camera.shutil, "which", lambda name: name)  # "ffmpeg is on PATH"
    monkeypatch.setattr(
        camera.subprocess, "Popen", lambda *a, **k: pytest.fail("ffmpeg launched without fps")
    )
    from tests.test_v01_features import _CAM

    frames = camera.iter_camera_frames(_CAM, output_width=64, output_height=36)
    with pytest.raises(ValueError, match="pass fps=30"):
        next(frames)
