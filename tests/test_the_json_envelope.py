"""
Every JSON the CLI prints is one envelope, and an interruption is never 0.

The suite settled the contract on 2026-12-28 (see
:mod:`capture_helper.envelope`). ``list-sources``, ``pick-source`` and
``scene-show`` print ``{"ok", "data", "error"}``. ``scene-auto`` without
``--output`` prints a scene document meant for a file, so it stays bare.
``stream-mic`` stopped by Ctrl-C exited 0, as if it had finished: it now exits
130, the shell convention. Nothing here opens a device.
"""

from __future__ import annotations

import json

import pytest
from click.testing import CliRunner

import capture_helper.cli as cli_module
from capture_helper.cli import cli


def test_list_sources_is_wrapped(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_module, "list_sources", lambda _kind: [{"name": "mic"}])
    result = CliRunner().invoke(cli, ["list-sources"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {"ok": True, "data": [{"name": "mic"}], "error": None}


def test_no_device_is_a_failed_envelope(monkeypatch: pytest.MonkeyPatch) -> None:
    def none(*_args, **_kwargs):
        raise RuntimeError("no microphone matches 'usb'")

    monkeypatch.setattr(cli_module, "pick_source", none)
    result = CliRunner().invoke(cli, ["pick-source", "--kind", "microphone", "--name", "usb"])
    assert result.exit_code == 1
    assert json.loads(result.stdout)["error"] == {
        "type": "RuntimeError",
        "message": "no microphone matches 'usb'",
    }


def test_ctrl_c_on_stream_mic_exits_130(monkeypatch: pytest.MonkeyPatch) -> None:
    def interrupted(*_args, **_kwargs):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli_module, "pick_source", lambda *_a, **_k: {"name": "mic"})
    monkeypatch.setattr(cli_module, "_stream_mic_to_stdout_async", interrupted)
    assert CliRunner().invoke(cli, ["stream-mic"]).exit_code == 130
