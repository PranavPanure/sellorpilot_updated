@echo off
REM Launch SellerPilot AI from cmd.exe, Explorer or a shortcut.
REM All arguments pass through to run.ps1, e.g.  run.cmd -WithServices -Seed
REM -ExecutionPolicy Bypass applies to this process only and changes no machine policy.
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
set "EXITCODE=%ERRORLEVEL%"

REM Hold the window open only when something failed, so a double-click from Explorer
REM does not close on an error message. A successful run either serves (and keeps the
REM window busy) or prints and exits, and automation is never blocked.
REM Set SELLERPILOT_NO_PAUSE=1 to suppress this entirely.
if not "%EXITCODE%"=="0" if not defined SELLERPILOT_NO_PAUSE (
    echo.
    echo Exited with code %EXITCODE%.
    pause
)
exit /b %EXITCODE%
