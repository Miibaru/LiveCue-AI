@echo off
setlocal
pushd "%~dp0"
if errorlevel 1 goto root_error
if not exist ".venv-app\Scripts\python.exe" goto python_error
".venv-app\Scripts\python.exe" -B "scripts\launch_app.py"
set "LIVECUE_EXIT=%ERRORLEVEL%"
goto finished
:python_error
echo [LiveCue] Python missing: .venv-app\Scripts\python.exe
set "LIVECUE_EXIT=2"
:finished
popd
if "%LIVECUE_EXIT%"=="0" exit /b 0
echo [LiveCue] Exit code: %LIVECUE_EXIT%
pause
exit /b %LIVECUE_EXIT%
:root_error
echo [LiveCue] Cannot open project folder. Exit code: 2
pause
exit /b 2
