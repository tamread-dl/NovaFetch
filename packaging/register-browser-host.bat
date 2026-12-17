@echo off
rem Register NovaFetch with Chrome/Edge/Firefox (portable installs).
rem The Setup installer does this automatically; portable users run
rem this once. It writes the native-messaging host manifest and the
rem HKCU registry keys pointing at novafetch-host.exe in this folder.
setlocal
cd /d "%~dp0"
if not exist novafetch-cli.exe (
    echo ERROR: novafetch-cli.exe not found next to this script.
    echo Run it from inside the NovaFetch portable folder.
    pause
    exit /b 1
)
novafetch-cli.exe install-browser-host
echo.
echo Next: load the "extension" folder in your browser
echo   Chrome: chrome://extensions - Developer mode - Load unpacked
echo   Edge:   edge://extensions   - Developer mode - Load unpacked
pause
