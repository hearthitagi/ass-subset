@echo off
setlocal
cd /d "%~dp0"

set "PYW="
for /f "delims=" %%i in ('where pythonw 2^>nul') do if not defined PYW set "PYW=%%i"
if not defined PYW if exist "E:\python\pythonw.exe" set "PYW=E:\python\pythonw.exe"

if not defined PYW (
    echo [ERROR] pythonw.exe not found.
    echo Install Python 3 and add it to PATH, or edit this file and set the full path.
    pause
    exit /b 1
)

start "" "%PYW%" "%~dp0ass_subset.py" --gui
exit /b 0
