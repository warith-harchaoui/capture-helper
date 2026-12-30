"""Capture Helper: Model Context Protocol (MCP) surface.

A thin adapter that exposes the FastAPI app from :mod:`capture_helper.api` as
MCP tools, so any MCP-aware host (an agent runtime, an IDE integration, a
custom shell) can call the camera/microphone capture layer as first-class
tools: device enumeration and selection, one-shot camera/mic capture, live
preview (JPEG/MJPEG/mic level), and the scene configurator (save/load/
auto-populate). Uses `fastmcp` (https://github.com/PrefectHQ/fastmcp):
one wrapper publishes the whole existing HTTP surface, so the routes are
never duplicated.

**Caveat for MCP hosts:** several tools here (``capture_camera``,
``capture_mic``, ``preview_camera_jpg``, ``preview_camera_mjpeg``,
``preview_mic_level``) open a REAL local camera or microphone device on the
machine running this server. An agent calling them will trigger an actual
hardware capture, not a simulation — treat them with the same care as any
other tool that touches physical I/O.

Install the extra to pull in ``fastmcp``::

    pip install "capture-helper[mcp]"

Then run the server (HTTP API + MCP endpoint at ``/mcp``)::

    capture-helper-mcp                 # console entry point
    python -m capture_helper.mcp       # equivalent

Author
------
Warith Harchaoui, Ph.D. — https://linkedin.com/in/warith-harchaoui/
"""

from __future__ import annotations

import logging
import os
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import os_helper as osh

try:
    from fastmcp import FastMCP
except ImportError as exc:  # pragma: no cover - exercised only without the extra
    _msg = 'The MCP surface needs the [mcp] extra: pip install "capture-helper[mcp]"'
    # Run as the console script, a traceback would bury this one useful line;
    # a library import keeps the ImportError its callers catch.
    if os.path.basename(sys.argv[0]).startswith("capture-helper-mcp"):
        raise SystemExit(_msg) from None
    raise ImportError(_msg) from exc

# Reuse the exact same FastAPI app: MCP is a thin wrapper on top, no new routes.
from capture_helper.api import app

# Publish the HTTP endpoints (sources / pick / input-args / capture / preview /
# scene) as MCP tools.
mcp = FastMCP.from_fastapi(
    app=app,
    name="capture-helper",
    instructions=(
        "capture-helper MCP tools: enumerate and select local camera/microphone "
        "devices, capture short camera-frame or microphone clips, live preview "
        "(JPEG snapshot, MJPEG stream, mic level), and the reusable scene "
        "configurator (save / load / auto-populate). Several tools open a real "
        "local camera or microphone — see this module's docstring."
    ),
)
_mcp_app = mcp.http_app(path="/mcp", json_response=True)
_orig_lifespan = app.router.lifespan_context


@asynccontextmanager
async def _mcp_lifespan(target_app: Any) -> AsyncIterator[None]:
    """Run the API's own lifespan and FastMCP's together, the MCP one inside.

    FastMCP's session manager only starts in its app's lifespan, which a mounted
    sub-app never gets: without this wrapper ``/mcp`` has no session manager
    to serve its requests.
    """
    async with _orig_lifespan(target_app), _mcp_app.lifespan(target_app):
        yield


app.router.lifespan_context = _mcp_lifespan
for _route in _mcp_app.routes:
    app.router.routes.append(_route)


def main(argv: list[str] | None = None) -> None:
    """Console entry point (``capture-helper-mcp``): serve the API + MCP endpoint.

    Boots the FastAPI app (now serving both the plain HTTP routes and the
    ``/mcp`` MCP endpoint) with uvicorn in a single worker. Local-first: binds
    to loopback by default (override with ``--host`` / ``--port`` or
    ``CAPTURE_HELPER_HOST`` / ``CAPTURE_HELPER_PORT``). A click command, so ``--help``
    answers instead of starting the server.
    """
    import click

    @click.command(context_settings={"help_option_names": ["-h", "--help"]})
    @click.option("--host", envvar="CAPTURE_HELPER_HOST", default="127.0.0.1", show_default=True)
    @click.option("--port", envvar="CAPTURE_HELPER_PORT", default=8003, type=int, show_default=True)
    def serve(host: str, port: int) -> None:
        """Serve the Capture Helper API and its MCP endpoint (/mcp)."""
        import uvicorn

        # Library warnings reach stderr with their logger name; uvicorn keeps
        # its own access and error loggers.
        osh.init_logging(level=logging.WARNING, stdout=False)
        print(f"Capture Helper API + MCP -> http://{host}:{port}  (MCP at /mcp)")
        uvicorn.run(app, host=host, port=port, workers=1)

    serve.main(args=argv, prog_name="capture-helper-mcp")


if __name__ == "__main__":  # pragma: no cover
    main()
