"""
Capture Helper — click-based command-line interface.

The one command-line surface: same operations as the library
(identical subcommand names, identical flag semantics), but implemented
with :mod:`click` so users who already have a click-native shell setup
(bash / zsh completion via ``click.shell_completion``, colored ``--help``,
nested command groups) can plug it in without friction. Installed as
the ``capture-helper`` entry point in ``pyproject.toml``.

Design notes
------------
- Subcommands mirror ``capture-helper`` (the argparse twin) so both
  CLIs can be introspected identically by higher layers (FastAPI, MCP).
- Flags reuse the argparse names (``--kind`` / ``--name`` / …) rather
  than the more idiomatic click positional style — consistency across
  the two CLIs beats micro-idiomaticity here.
- A library exception (e.g. ``pick_source``'s ``ValueError`` when no
  device matches) is caught by the ``main()`` entry point and printed as
  one clean ``Error: ...`` line + exit 1 — click's own error handling
  only covers its own ``ClickException``/usage errors, not arbitrary
  exceptions raised inside a command body.

Usage Example
-------------
>>> #   capture-helper list-sources
>>> #   capture-helper pick-source --kind camera --name FaceTime
>>> #   capture-helper input-args --kind microphone --index 0
>>> #   capture-helper capture-camera --output-dir frames/ \\
>>> #       --output-width 640 --output-height 360 --max-frames 30
>>> #   capture-helper capture-mic --output mic.wav --seconds 3

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import asyncio
import json
import logging
import struct
import sys
import wave
import zlib
from pathlib import Path

import click
import numpy as np
import os_helper as osh
from os_helper import envelope

# Same underlying functions as the argparse twin — one source of truth.
from . import (
    Source,
    SourceKind,
    ffmpeg_input_args,
    iter_camera_frames,
    iter_mic_audio,
    list_sources,
    pick_source,
    resolve_scene_sources,
    save_scene,
    scene_from_available_devices,
    validate_scene,
)
from .scene import load_scene

# ---------------------------------------------------------------------------
# Top-level group
#
# ``invoke_without_command=False`` forces the user to name a subcommand;
# ``context_settings`` widens the help output so long option lists stay
# readable on modern terminals.
# ---------------------------------------------------------------------------


class _Group(envelope.Group):
    """The command group: one JSON envelope, one error line (see envelope)."""

    # scene-auto prints a scene document meant for a file, so it stays bare.
    json_by_default = frozenset({"list-sources", "pick-source", "scene-show"})


@click.group(
    cls=_Group,
    epilog="⭐️ on GitHub: https://github.com/warith-harchaoui/capture-helper",
    context_settings={"help_option_names": ["-h", "--help"], "max_content_width": 100},
)
# ``-V`` beside ``--version``, as the argparse door offered.
@click.version_option(None, "-V", "--version", prog_name="capture-helper")
def cli() -> None:
    """Capture Helper — cameras and microphones from the shell."""
    # Nothing to do at the group level — every subcommand carries its
    # own arguments and side effects.


# ---------------------------------------------------------------------------
# list-sources
# ---------------------------------------------------------------------------


@cli.command("list-sources")
@click.option(
    "--kind",
    type=click.Choice(["camera", "microphone"]),
    default=None,
    help="Filter to one kind; omit to list both.",
)
def list_sources_cmd(kind: SourceKind | None) -> None:
    """Enumerate available capture devices (JSON output)."""
    envelope.emit(list_sources(kind))


# ---------------------------------------------------------------------------
# pick-source
# ---------------------------------------------------------------------------


@cli.command("pick-source")
@click.option("--kind", type=click.Choice(["camera", "microphone"]), required=True)
@click.option("--name", default=None, help="Case-insensitive substring on the device name.")
@click.option("--index", type=int, default=None, help="Exact index match.")
def pick_source_cmd(kind: SourceKind, name: str | None, index: int | None) -> None:
    """Pick a single capture device by kind / name / index (JSON output)."""
    src = pick_source(kind, name_substring=name, index=index)
    envelope.emit(src)


# ---------------------------------------------------------------------------
# input-args
# ---------------------------------------------------------------------------


@cli.command("input-args")
@click.option("--kind", type=click.Choice(["camera", "microphone"]), required=True)
@click.option("--name", default=None, help="Case-insensitive substring on the device name.")
@click.option("--index", type=int, default=None, help="Exact index match.")
def input_args_cmd(kind: SourceKind, name: str | None, index: int | None) -> None:
    """Print the ffmpeg ``-f DRIVER -i SPEC`` argv fragment for a resolved device."""
    src = pick_source(kind, name_substring=name, index=index)
    click.echo(" ".join(ffmpeg_input_args(src)))


# ---------------------------------------------------------------------------
# capture-camera
# ---------------------------------------------------------------------------


def _png_bytes(frame: np.ndarray) -> bytes:
    """Encode one ``(height, width, 3)`` bgr24 frame as an 8-bit RGB PNG.

    Standard library only (zlib + struct): an image dependency for a few
    frames written from the shell would weigh more than it gives. Raw bgr24
    files opened in no viewer, so a newcomer had to guess width, height and
    channel order to see a single frame.

    Parameters
    ----------
    frame : np.ndarray
        ``uint8`` array of shape ``(height, width, 3)``, channels B, G, R.

    Returns
    -------
    bytes
        A complete PNG file.
    """
    height, width = frame.shape[:2]
    rgb = np.ascontiguousarray(frame[:, :, ::-1], dtype=np.uint8)
    # Each scanline starts with filter type 0 (none).
    raw = b"".join(b"\x00" + rgb[row].tobytes() for row in range(height))

    def chunk(tag: bytes, data: bytes) -> bytes:
        body = tag + data
        return struct.pack(">I", len(data)) + body + struct.pack(">I", zlib.crc32(body))

    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)  # 8-bit RGB
    return (
        b"\x89PNG\r\n\x1a\n"
        + chunk(b"IHDR", header)
        + chunk(b"IDAT", zlib.compress(raw, 6))
        + chunk(b"IEND", b"")
    )


@cli.command("capture-camera")
@click.option("--name", default=None, help="Case-insensitive substring on the device name.")
@click.option("--index", type=int, default=None, help="Exact index match.")
@click.option(
    "--output-dir",
    required=True,
    type=click.Path(),
    help="Folder that receives the captured frames.",
)
@click.option("--width", type=int, default=None, help="Capture-side width (before decode).")
@click.option("--height", type=int, default=None, help="Capture-side height (before decode).")
@click.option("--fps", type=float, default=None, help="Capture-side frame rate.")
@click.option(
    "--output-width", type=int, default=None, help="Post-decode output width (scale-fit-and-pad)."
)
@click.option(
    "--output-height", type=int, default=None, help="Post-decode output height (scale-fit-and-pad)."
)
@click.option(
    "--pad-color",
    default="black",
    show_default=True,
    help="Pad colour when scale-fit-and-pad applies.",
)
@click.option(
    "--max-frames", type=int, default=30, show_default=True, help="Stop after this many frames."
)
@click.option(
    "--format",
    "image_format",
    type=click.Choice(["png", "bgr24"]),
    default="png",
    show_default=True,
    help="png opens in any viewer; bgr24 is the raw frame, width x height x 3 bytes, B G R.",
)
def capture_camera_cmd(
    name: str | None,
    index: int | None,
    output_dir: str,
    width: int | None,
    height: int | None,
    fps: float | None,
    output_width: int | None,
    output_height: int | None,
    pad_color: str,
    max_frames: int,
    image_format: str,
) -> None:
    """Capture N frames from a camera and write them to ``--output-dir``, PNG by default."""
    src = pick_source("camera", name_substring=name, index=index)
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    for i, frame in enumerate(
        iter_camera_frames(
            src,
            width=width,
            height=height,
            fps=fps,
            output_width=output_width,
            output_height=output_height,
            pad_color=pad_color,
            max_frames=max_frames,
        )
    ):
        p = out_dir / f"frame_{i:06d}.{image_format}"
        p.write_bytes(_png_bytes(frame) if image_format == "png" else frame.tobytes())
        click.echo(str(p))


# ---------------------------------------------------------------------------
# capture-mic
# ---------------------------------------------------------------------------


async def _mic_to_wav_async(
    src: Source,
    out_path: Path,
    *,
    target_sample_rate: int,
    to_mono: bool,
    frame_ms: int,
    max_frames: int | None,
) -> int:
    """Same helper as the argparse twin — collect PCM, write WAV."""
    # Buffer int16 samples in memory. Fine for a few seconds; longer
    # recordings should use the library directly.
    chunks: list[np.ndarray] = []
    async for frame in iter_mic_audio(
        src,
        target_sample_rate=target_sample_rate,
        to_mono=to_mono,
        frame_ms=frame_ms,
        max_frames=max_frames,
    ):
        chunks.append(frame["pcm"])
    # iter_mic_audio raises when ffmpeg delivers nothing (permission denied,
    # device busy), so ``chunks`` is never empty here; main() turns that
    # RuntimeError into one ``Error:`` line and exit 1.
    audio = np.concatenate(chunks, axis=0)
    if audio.ndim == 1:
        n_channels = 1
        interleaved = audio
    else:
        n_channels = audio.shape[1]
        interleaved = audio.reshape(-1)

    pcm16 = np.clip(interleaved * 32767.0, -32768.0, 32767.0).astype("<i2")
    with wave.open(str(out_path), "wb") as wf:
        wf.setnchannels(n_channels)
        wf.setsampwidth(2)
        wf.setframerate(target_sample_rate)
        wf.writeframes(pcm16.tobytes())
    click.echo(str(out_path))
    return 0


@cli.command("capture-mic")
@click.option("--name", default=None, help="Case-insensitive substring on the device name.")
@click.option("--index", type=int, default=None, help="Exact index match.")
@click.option("--output", required=True, type=click.Path(), help="Output WAV path.")
@click.option(
    "--seconds", type=float, default=3.0, show_default=True, help="Recording duration in seconds."
)
@click.option(
    "--sample-rate", type=int, default=16000, show_default=True, help="Target sample rate in Hz."
)
@click.option("--frame-ms", type=int, default=20, show_default=True, help="Frame duration in ms.")
@click.option(
    "--mono/--no-mono",
    default=True,
    show_default=True,
    help="Downmix to one channel, or deliver two channels (a mono device is duplicated).",
)
def capture_mic_cmd(
    name: str | None,
    index: int | None,
    output: str,
    seconds: float,
    sample_rate: int,
    frame_ms: int,
    mono: bool,
) -> None:
    """Record N seconds of microphone audio to a WAV file."""
    frames_per_sec = max(1, 1000 // frame_ms)
    max_frames = int(seconds * frames_per_sec)
    src = pick_source("microphone", name_substring=name, index=index)
    rc = asyncio.run(
        _mic_to_wav_async(
            src,
            Path(output),
            target_sample_rate=sample_rate,
            to_mono=mono,
            frame_ms=frame_ms,
            max_frames=max_frames,
        )
    )
    if rc != 0:
        sys.exit(rc)


# ---------------------------------------------------------------------------
# stream-mic
# ---------------------------------------------------------------------------


async def _stream_mic_to_stdout_async(
    src: Source,
    *,
    target_sample_rate: int,
    to_mono: bool,
    frame_ms: int,
    max_frames: int | None,
) -> int:
    """Same helper as the argparse twin — pipe live PCM straight to stdout.

    No WAV header, nothing buffered: raw f32le bytes as each frame
    arrives, flushed immediately, matching ffmpeg's own ``-f f32le -``
    convention used everywhere else in this codebase.
    """
    out = sys.stdout.buffer
    try:
        async for frame in iter_mic_audio(
            src,
            target_sample_rate=target_sample_rate,
            to_mono=to_mono,
            frame_ms=frame_ms,
            max_frames=max_frames,
        ):
            pcm = np.ascontiguousarray(frame["pcm"], dtype=np.float32)
            out.write(pcm.tobytes())
            out.flush()
    except BrokenPipeError:
        return 0
    # A microphone that delivers nothing raises RuntimeError in iter_mic_audio;
    # main() turns it into one ``Error:`` line and exit 1.
    return 0


@cli.command("stream-mic")
@click.option("--name", default=None, help="Case-insensitive substring on the device name.")
@click.option("--index", type=int, default=None, help="Exact index match.")
@click.option(
    "--seconds",
    type=float,
    default=None,
    help="Stop after this many seconds (default: unbounded — run until stopped).",
)
@click.option(
    "--sample-rate", type=int, default=16000, show_default=True, help="Target sample rate in Hz."
)
@click.option("--frame-ms", type=int, default=20, show_default=True, help="Frame duration in ms.")
@click.option(
    "--mono/--no-mono",
    default=True,
    show_default=True,
    help="Downmix to one channel, or deliver two channels (a mono device is duplicated).",
)
def stream_mic_cmd(
    name: str | None,
    index: int | None,
    seconds: float | None,
    sample_rate: int,
    frame_ms: int,
    mono: bool,
) -> None:
    """Stream live microphone PCM (raw f32le) to stdout, unbounded by default.

    The primitive an external live pipeline (Rust core, another language)
    spawns as a subprocess and reads from, the same way it would spawn
    ffmpeg directly.
    """
    max_frames: int | None = None
    if seconds is not None:
        frames_per_sec = max(1, 1000 // frame_ms)
        max_frames = int(seconds * frames_per_sec)
    src = pick_source("microphone", name_substring=name, index=index)
    # Ctrl-C reaches the group, which exits 130: an interrupted stream did not finish.
    rc = asyncio.run(
        _stream_mic_to_stdout_async(
            src,
            target_sample_rate=sample_rate,
            to_mono=mono,
            frame_ms=frame_ms,
            max_frames=max_frames,
        )
    )
    if rc != 0:
        sys.exit(rc)


# ---------------------------------------------------------------------------
# Scene configurator subcommands — mirror the argparse twin's names / flags.
# ---------------------------------------------------------------------------


@cli.command("scene-auto")
@click.option("--name", default="auto", show_default=True, help="Scene name.")
@click.option(
    "--output",
    type=click.Path(),
    default=None,
    help="Write the scene JSON here; omit to print to stdout.",
)
def scene_auto_cmd(name: str, output: str | None) -> None:
    """Emit a scene auto-populated from this host's cameras / microphones."""
    # Seed a scene from the host's devices, then persist or print it.
    scene = scene_from_available_devices(name)
    if output:
        click.echo(save_scene(scene, output))
    else:
        click.echo(json.dumps(scene, indent=2))


@cli.command("scene-validate")
@click.option("--input", "input_", required=True, type=click.Path(), help="Scene JSON file.")
def scene_validate_cmd(input_: str) -> None:
    """Validate a scene JSON file (exit 0 when well-formed)."""
    # ``load_scene`` validates on read; re-validate explicitly for clarity.
    scene = load_scene(input_)
    validate_scene(scene)
    click.echo(f"ok: {input_} is a valid scene ({len(scene['sources'])} source(s))")


@cli.command("scene-show")
@click.option("--input", "input_", required=True, type=click.Path(), help="Scene JSON file.")
def scene_show_cmd(input_: str) -> None:
    """Load a scene and report how each source resolves on this machine."""
    scene = load_scene(input_)
    # Map each recipe onto a live device (or an error) on this host.
    resolved = resolve_scene_sources(scene)
    report = {
        "name": scene["name"],
        "canvas": [scene["width"], scene["height"]],
        "sources": [
            {
                "label": r["scene_source"]["label"],
                "kind": r["scene_source"]["kind"],
                "resolved": r["resolved"],
                "error": r["error"],
            }
            for r in resolved
        ],
    }
    envelope.emit(report)


def main() -> None:
    """Console entry point (``capture-helper``).

    Click's own error handling only special-cases ``ClickException``/
    ``Abort`` (and a broken pipe) — a plain library exception (e.g. from
    ``pick_source``) would otherwise propagate as a raw Python traceback
    instead of a clean CLI error. This wraps the whole invocation and
    translates that last case into a one-line stderr message + exit 1;
    click's own control flow (usage errors, ``--help``, an explicit
    ``sys.exit(1)`` in a subcommand) already raises ``SystemExit``, a
    ``BaseException`` this does not catch, so it passes through untouched.
    """
    osh.console_never_refuses_a_character()
    # Warnings go to stderr with their logger name; stdout carries the result
    # (often a JSON envelope) and nothing else. INFO progress stays quiet.
    osh.init_logging(level=logging.WARNING, stdout=False)
    try:
        cli()
    except Exception as err:  # noqa: BLE001 — last resort: see docstring
        click.echo(f"Error: {err}", err=True)
        sys.exit(1)


if __name__ == "__main__":  # pragma: no cover
    main()
