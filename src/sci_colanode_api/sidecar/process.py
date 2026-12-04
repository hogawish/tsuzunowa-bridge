# Modified for Tsuzunowa Bridge: manage only the sidecar process we start.
from __future__ import annotations

import asyncio
import os
import socket
import subprocess
import sys
from pathlib import Path

import httpx

from sci_colanode_api.config import Settings, get_settings

_process: subprocess.Popen[str] | None = None


def _sidecar_env(settings: Settings) -> dict[str, str]:
    env = os.environ.copy()
    vendor_modules = str(Path(settings.sidecar_dir).parent / "vendor" / "colanode" / "node_modules")
    sidecar_modules = str(Path(settings.sidecar_dir) / "node_modules")
    node_path = os.pathsep.join(
        [p for p in [sidecar_modules, vendor_modules, env.get("NODE_PATH", "")] if p]
    )
    env.update(
        {
            "COLANODE_DATA_DIR": settings.colanode_data_dir,
            "COLANODE_ASSETS_DIR": settings.colanode_assets_dir,
            "SIDECAR_HOST": settings.sidecar_host,
            "SIDECAR_PORT": str(settings.sidecar_port),
            "NODE_PATH": node_path,
        }
    )
    return env


async def wait_healthy(settings: Settings, *, timeout: float = 60.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    url = settings.sidecar_url.rstrip("/") + "/health"
    async with httpx.AsyncClient(timeout=2.0, trust_env=False) as client:
        while True:
            if _process is not None and _process.poll() is not None:
                raise RuntimeError(f'Sidecar exited with code {_process.returncode}')
            try:
                response = await client.get(url)
                if response.status_code == 200:
                    return
            except Exception:
                pass
            if asyncio.get_event_loop().time() >= deadline:
                raise TimeoutError(f"Sidecar did not become healthy at {url}")
            await asyncio.sleep(0.5)


async def ensure_sidecar(
    settings: Settings | None = None,
    *,
    restart: bool = False,
) -> None:
    global _process
    settings = settings or get_settings()

    if restart:
        stop_sidecar()

    if _process is not None and _process.poll() is None:
        await wait_healthy(settings)
        return

    if not settings.sidecar_auto_start:
        await wait_healthy(settings, timeout=2.0)
        return

    sidecar_dir = Path(settings.sidecar_dir)
    entry = sidecar_dir / "src" / "index.ts"
    if not entry.exists():
        raise FileNotFoundError(f"Sidecar entry not found: {entry}")

    with socket.socket() as check:
        try:
            check.bind((settings.sidecar_host, settings.sidecar_port))
        except OSError as exc:
            raise RuntimeError(f"Sidecar cannot bind {settings.sidecar_url}") from exc

    _process = subprocess.Popen(
        ["node", "--import", "tsx", str(entry)],
        cwd=str(sidecar_dir),
        env=_sidecar_env(settings),
        stdout=sys.stderr,
        text=True,
    )
    try:
        await wait_healthy(settings, timeout=90.0)
    except Exception:
        stop_sidecar()
        raise


def stop_sidecar() -> None:
    global _process
    if _process is not None:
        if _process.poll() is None:
            _process.terminate()
            try:
                _process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                _process.kill()
                _process.wait()
        _process = None
