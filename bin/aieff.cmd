@echo off
rem Repository launcher for maintenance commands (install, deploy, doctor...). Set AIEFF_PYTHON to pick the interpreter.
setlocal EnableExtensions EnableDelayedExpansion
set "_AIEFF_BATCH_CMDLINE=!CMDCMDLINE!"
setlocal DisableDelayedExpansion
set "AIEFF_PY=%AIEFF_PYTHON%"
if not defined AIEFF_PY set "AIEFF_PY=python"
"%AIEFF_PY%" -I -B "%~dp0aieff.py" %*
exit /b %errorlevel%
