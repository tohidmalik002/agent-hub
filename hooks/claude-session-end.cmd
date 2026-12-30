@echo off
rem Claude Code SessionEnd hook: queue the session for the hub journal (stdin = hook JSON).
rem Interpreter: %HUB_PYTHON%, else the hub's .venv, else python on PATH. Never blocks the harness and always
rem exits 0; a python failure is noted in %HUB_HOME%\logs\capture.log.
setlocal
set "PY="
if defined HUB_PYTHON set "PY=%HUB_PYTHON:"=%"
if not defined PY if exist "%~dp0..\.venv\Scripts\python.exe" set "PY=%~dp0..\.venv\Scripts\python.exe"
if not defined PY set "PY=python"
set "LOGDIR=%USERPROFILE%\.agent-hub\logs"
if defined HUB_HOME set "LOGDIR=%HUB_HOME:"=%\logs"
pushd "%~dp0.." || exit /b 0
"%PY%" -m hub.capture --from claude >nul 2>&1
set "RC=%ERRORLEVEL%"
popd
if not "%RC%"=="0" (
  if not exist "%LOGDIR%" mkdir "%LOGDIR%" >nul 2>&1
  (echo %DATE% %TIME% claude-session-end.cmd: python exited %RC%) >>"%LOGDIR%\capture.log" 2>nul
)
exit /b 0
