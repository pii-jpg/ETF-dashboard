@echo off
cd /d "%~dp0"
setlocal
set "DEPS=import pandas, xlrd"
set "CODEX_PY=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
set "LOCAL_PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
set "PYTHONPATH=%~dp0..\.pydeps"

rem Pick the first interpreter that can ACTUALLY import what the build scripts need.
rem Checking that the exe exists is not enough: an interpreter can be present and
rem still die on "No module named xlrd", which is how the index-weights build silently
rem failed on every launch even though the page itself came up fine.
if not exist "%CODEX_PY%" goto :try_local
"%CODEX_PY%" -c "%DEPS%" >nul 2>nul
if errorlevel 1 goto :try_local
set PY="%CODEX_PY%"
goto :found

:try_local
if not exist "%LOCAL_PY%" goto :try_py
"%LOCAL_PY%" -c "%DEPS%" >nul 2>nul
if errorlevel 1 goto :try_py
set PY="%LOCAL_PY%"
goto :found

:try_py
where py >nul 2>nul
if errorlevel 1 goto :try_python
py -3 -c "%DEPS%" >nul 2>nul
if errorlevel 1 goto :try_python
set PY=py -3
goto :found

:try_python
where python >nul 2>nul
if errorlevel 1 goto :no_python
python -c "%DEPS%" >nul 2>nul
if errorlevel 1 goto :weak_python
set PY=python
goto :found

:weak_python
rem Start anyway so the page opens on the data already on disk, but say what will break.
echo [warn] No Python with pandas and xlrd was found.
echo [warn] The dashboard starts, but the data build will fail. Install them with:
echo [warn]     python -m pip install pandas xlrd
set PY=python
goto :found

:found
rem Start the server first and open the page at once, rendering from the data already on disk.
rem The data build runs inside the server in the background; the page picks the new data
rem up on its next auto refresh.
%PY% server.py --open --build
goto :end

:no_python
echo Python 3 was not found.
echo Please install Python 3 or run this project inside Codex.

:end
pause
