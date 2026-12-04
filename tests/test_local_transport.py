import asyncio
import socket

import pytest
from pydantic import ValidationError

from sci_colanode_api.config import Settings
from sci_colanode_api.sidecar.process import ensure_sidecar


def test_mcp_uses_only_the_configured_loopback_port():
    settings = Settings(public_base_url="http://127.0.0.1:19786/")
    assert settings.local_hosts == ["localhost:19786", "127.0.0.1:19786"]
    assert settings.local_origins == ["http://localhost:19786", "http://127.0.0.1:19786"]
    with pytest.raises(ValidationError):
        Settings(public_base_url="https://bridge.example.invalid")


def test_sidecar_does_not_stop_an_existing_listener(tmp_path):
    entry = tmp_path / "src" / "index.ts"
    entry.parent.mkdir()
    entry.touch()
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        port = listener.getsockname()[1]
        settings = Settings(
            sidecar_auto_start=True,
            sidecar_dir=str(tmp_path),
            sidecar_port=port,
            sidecar_url=f"http://127.0.0.1:{port}",
        )
        with pytest.raises(RuntimeError, match="Sidecar cannot bind"):
            asyncio.run(ensure_sidecar(settings, restart=True))
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            pass
