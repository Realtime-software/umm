@echo off
rem umm_cmd - run command lines received as UMM messages.  See umm/modules/cmd.py.
rem Windows twin of bin/umm_cmd: uses %UMM_PYTHON% or python.
setlocal
set "ROOT=%~dp0.."
if defined PYTHONPATH (set "PYTHONPATH=%ROOT%;%PYTHONPATH%") else (set "PYTHONPATH=%ROOT%")
if not defined UMM_PYTHON (where python >nul 2>nul && set "UMM_PYTHON=python" || set "UMM_PYTHON=py")
"%UMM_PYTHON%" -m umm.modules.cmd %*
exit /b %ERRORLEVEL%
