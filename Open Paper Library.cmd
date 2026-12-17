@echo off
setlocal
set "PYTHONUTF8=1"
uv run "%~dp0_kb_build\embed_index\paper_index.py" library serve %*
if errorlevel 1 pause
