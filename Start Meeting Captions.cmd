@echo off
setlocal
where python.exe >nul 2>&1
if errorlevel 1 goto use_launcher
python.exe -B "%~dp0LiveCaptionAssistant.pyw" %*
goto finished

:use_launcher
where py.exe >nul 2>&1
if errorlevel 1 (
    echo Python 3.10 or newer is required to open Live Caption Assistant.
    pause
    exit /b 1
)
py.exe -3 -B "%~dp0LiveCaptionAssistant.pyw" %*

:finished
set "assistant_exit=%errorlevel%"
if not "%assistant_exit%"=="0" pause
exit /b %assistant_exit%
