@echo off
rem Rebuilds aieff_launcher.exe with the Microsoft C compiler (Visual Studio Build Tools, "Desktop development with C++").
rem Run it from a "x64 Native Tools Command Prompt", or set VCVARS to the full path of vcvars64.bat.
setlocal
if defined VCVARS call "%VCVARS%" >nul
where cl >nul 2>nul || (echo cl.exe not found: open an x64 Native Tools Command Prompt or set VCVARS. & exit /b 1)
cd /d "%~dp0"
cl /nologo /O1 /MT /W3 aieff_launcher.c /Fe:aieff_launcher.exe /link /SUBSYSTEM:CONSOLE || exit /b 1
del aieff_launcher.obj 2>nul
