@echo off
setlocal EnableExtensions

rem ===========================================================================
rem  UMM Surveillance for Windows.cmd  --  the cameras, for this UMM folder
rem
rem  Double-click it.  It runs umm_manager.py with pythonw, so no console
rem  window stays open: it opens in its own window (once Install
rem  the app window has run, on the Manager's Setup page) or in the browser.
rem  The Python: the folder's .venv first, then the Windows launcher (pyw),
rem  then pythonw on PATH, then a python.org install in the usual place.
rem ===========================================================================

set "UMM_DIR=%~dp0"
set "PYW="
if exist "%UMM_DIR%.venv\Scripts\pythonw.exe" set "PYW="%UMM_DIR%.venv\Scripts\pythonw.exe""
if not defined PYW (
    where pyw >nul 2>&1 && set "PYW=pyw -3"
)
if not defined PYW (
    where pythonw >nul 2>&1 && set "PYW=pythonw"
)
if not defined PYW call :find_installed
if defined PYW goto :run

echo UMM Surveillance needs Python 3.7 or later.
echo   Run runumm.cmd once: it offers to install Python with winget.
echo   Or install it from https://www.python.org/downloads/
pause
exit /b 9009

:run
start "" %PYW% "%UMM_DIR%umm_manager.py" --surveillance
endlocal
exit /b 0

:find_installed
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%D\pythonw.exe" set "PYW="%%D\pythonw.exe""
)
exit /b 0
