@echo off
setlocal EnableExtensions

rem ===========================================================================
rem  runumm.cmd  --  UMM system manager (Windows)
rem
rem  Thin wrapper around umm_ctl.py, kept in parity with the Unix `runumm`
rem  script so the same commands work on every platform, e.g.:
rem
rem      runumm start              start the core stack
rem      runumm start parser       run the bus monitor
rem      runumm stop               stop everything
rem      runumm status             show what is running
rem
rem  Works no matter which directory you call it from.
rem ===========================================================================

rem -- Directory this script lives in (includes a trailing backslash) ---------
set "UMM_DIR=%~dp0"

rem -- Make sure the launcher is sitting next to umm_ctl.py -------------------
if not exist "%UMM_DIR%umm_ctl.py" (
    echo runumm: error: umm_ctl.py was not found next to runumm.cmd.
    echo   Expected at: %UMM_DIR%umm_ctl.py
    exit /b 1
)

rem -- Choose a Python 3 interpreter (3.7 or later) ------------------------
rem  Prefer the official Windows launcher "py -3": it always picks a real
rem  Python 3.  Then "python" and "python3", then the versioned names
rem  python3.20 down to python3.7.  The Microsoft Store Python always
rem  provides its versioned name (python3.13), even where "python" and
rem  "python3" are still the Store's "install Python" stub; the stub fails
rem  the check, so it is skipped.  Last, a python.org install that is not
rem  on PATH.  If there is none, offer to install one with winget.
set "PYEXE="
rem  (no quotes around the whole of this one: they would let cmd see the <)
set PYCHECK=-c "import sys; sys.exit(sys.version_info[:2] < (3, 7))"
py -3 %PYCHECK% >nul 2>&1 && set "PYEXE=py -3"
if not defined PYEXE (
    python %PYCHECK% >nul 2>&1 && set "PYEXE=python"
)
if not defined PYEXE (
    python3 %PYCHECK% >nul 2>&1 && set "PYEXE=python3"
)
if not defined PYEXE (
    for /L %%N in (20,-1,7) do (
        if not defined PYEXE (
            python3.%%N %PYCHECK% >nul 2>&1 && set "PYEXE=python3.%%N"
        )
    )
)
if not defined PYEXE call :find_installed
if defined PYEXE goto :run

echo runumm: Python 3.7 or later was not found.
where winget >nul 2>&1 || goto :no_python
choice /c YN /m "Install Python 3.13 from python.org now, with winget"
if errorlevel 2 goto :no_python
winget install -e --id Python.Python.3.13 --scope user
call :find_installed
if defined PYEXE goto :run
echo   When the installation has finished, open a new window and run runumm again.
exit /b 9009

:no_python
echo   Install Python 3.7 or later from https://www.python.org/downloads/
echo   and tick "Add python.exe to PATH" in the installer.
exit /b 9009

rem -- Hand off to umm_ctl.py, forwarding every argument ----------------------
:run
%PYEXE% "%UMM_DIR%umm_ctl.py" %*
set "RC=%ERRORLEVEL%"
endlocal & exit /b %RC%

rem -- A python.org install in the usual per-user place -----------------------
:find_installed
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
    if exist "%%D\python.exe" set "PYEXE="%%D\python.exe""
)
exit /b 0
