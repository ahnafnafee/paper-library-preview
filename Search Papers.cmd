@echo off
setlocal
set "PYTHONUTF8=1"
chcp 65001 >nul
uv run "%~dp0_kb_build\embed_index\paper_index.py" library search %*
set "search_exit=%errorlevel%"
if "%~1"=="" pause
exit /b %search_exit%
