@echo off
REM Modified for Tsuzunowa Bridge: FastAPI starts its own sidecar.
set ROOT=%~dp0..
cd /d %ROOT%
.\.venv\Scripts\python -m sci_colanode_api.main
