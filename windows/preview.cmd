@echo off
setlocal
cd /d "%~dp0" || exit /b 1
py -3 -X utf8 -B "%~dp0preview.py"
if errorlevel 1 (
    echo Preview failed. See windows\HANDOFF.md for Python and Codex requirements.
    pause
    exit /b 1
)
