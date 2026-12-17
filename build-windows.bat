@echo off
rem NovaFetch Windows build: venv + deps + PyInstaller one-folder bundle.
rem Output: dist\NovaFetch\  (NovaFetch.exe, novafetch-cli.exe,
rem novafetch-host.exe, _internal\, extension\)
rem Requires Python 3.12+ on PATH (python.org, "Add to PATH" ticked).
setlocal enabledelayedexpansion
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo ERROR: python not found on PATH.
    echo Install Python 3.12+ from https://www.python.org/downloads/
    echo and tick "Add python.exe to PATH", then re-run this script.
    exit /b 1
)

if not exist .venv\Scripts\python.exe (
    echo Creating virtual environment...
    python -m venv .venv || goto :fail
)

echo Installing dependencies ^(this can take a few minutes^)...
.venv\Scripts\python -m pip install --upgrade pip || goto :fail
.venv\Scripts\python -m pip install -e ".[full]" pyinstaller pillow || goto :fail

echo Generating icons...
.venv\Scripts\python scripts\make_icon.py || goto :fail

echo Building bundle with PyInstaller...
.venv\Scripts\python -m PyInstaller packaging\novafetch.spec --noconfirm --distpath dist --workpath build\pyinstaller || goto :fail

echo Copying browser extension next to the executables...
if exist dist\NovaFetch\extension rmdir /s /q dist\NovaFetch\extension
xcopy /e /i /q extension dist\NovaFetch\extension >nul || goto :fail
copy /y packaging\register-browser-host.bat dist\NovaFetch\ >nul || goto :fail

echo.
echo Build complete: dist\NovaFetch\NovaFetch.exe
echo Optional next steps:
echo   portable zip : .venv\Scripts\python scripts\make_portable.py
echo   installer    : compile packaging\installer.iss with Inno Setup 6
echo   smoke test   : .venv\Scripts\python scripts\smoke_bundle.py dist\NovaFetch
exit /b 0

:fail
echo.
echo BUILD FAILED - see the error above.
exit /b 1
