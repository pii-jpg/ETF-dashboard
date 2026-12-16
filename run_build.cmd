@echo off
rem Scheduled entry point: rebuild the ETF data files without starting the dashboard.
rem Body is ASCII only on purpose -- cmd.exe reads .bat as the OEM code page, and a
rem UTF-8 Chinese comment would garble the line breaks and break the script.
rem Results go to data\build.log and data\build_status.json.
cd /d "%~dp0"
setlocal
set "DEPS=import pandas, xlrd"
set "CODEX_PY=%USERPROFILE%\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe"
set "LOCAL_PY=%LOCALAPPDATA%\Programs\Python\Python311\python.exe"
set "PYTHONPATH=%~dp0..\.pydeps"

rem Pick the first interpreter that can ACTUALLY import what the build scripts need.
rem Checking that the exe exists is not enough: an interpreter can be present and
rem still die on "No module named xlrd", which is exactly how the weights build used
rem to fail in silence under the Task Scheduler.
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
rem Run anyway with whatever Python exists: build_all.py records the failure in
rem data\build.log and build_status.json, which beats failing with no trace at all.
echo [warn] No Python with pandas and xlrd was found; the build will record errors.
echo [warn] Install them with: python -m pip install pandas xlrd
set PY=python
goto :found

:found
%PY% build_all.py --trigger scheduled
exit /b %errorlevel%

:no_python
echo Python 3 was not found.
exit /b 1
