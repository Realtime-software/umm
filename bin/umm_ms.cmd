@echo off
rem umm_ms - publish standard input as UMM messages.  See umm/tools/ms.py.
rem Windows twin of bin/umm_ms: uses %UMM_PYTHON% (set by umm_cmd) or python.
setlocal
set "ROOT=%~dp0.."
if defined PYTHONPATH (set "PYTHONPATH=%ROOT%;%PYTHONPATH%") else (set "PYTHONPATH=%ROOT%")
if not defined UMM_PYTHON (where python >nul 2>nul && set "UMM_PYTHON=python" || set "UMM_PYTHON=py")
"%UMM_PYTHON%" -m umm.tools.ms %*
exit /b %ERRORLEVEL%
