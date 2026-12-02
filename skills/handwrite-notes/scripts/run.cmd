@echo off
setlocal
set "DIR=%~dp0"
set "PYTHONUTF8=1"

rem Remember the caller's console code page (chcp prints "Active code page: 936"
rem or the localized equivalent) and restore it on exit, so this script does not
rem leave the caller's console state changed. NOTE: keep this file ASCII-only --
rem cmd.exe parses .cmd files in the console's current code page, so non-ASCII
rem comments corrupt the batch parsing.
set "OLDCP="
for /f "tokens=2 delims=:" %%c in ('chcp') do set "OLDCP=%%c"
set "OLDCP=%OLDCP: =%"
set "OLDCP=%OLDCP:.=%"
chcp 65001 >nul

rem Default writable venv in user cache; reuse existing scripts\.venv read-only if healthy.
if defined LOCALAPPDATA (
    set "VENV=%LOCALAPPDATA%\handwrite-notes-venv"
) else (
    set "VENV=%USERPROFILE%\handwrite-notes-venv"
)

if exist "%DIR%.venv\Scripts\python.exe" (
    "%DIR%.venv\Scripts\python.exe" -B -c "import PIL, numpy, handright" >nul 2>nul
    if not errorlevel 1 (
        set "VENV=%DIR%.venv"
        goto :run
    )
)

if exist "%VENV%\Scripts\python.exe" (
    "%VENV%\Scripts\python.exe" -B -c "import PIL, numpy, handright" >nul 2>nul
    if not errorlevel 1 goto :run
)

echo [setup] creating venv and installing dependencies (first run, ~1 minute)...
set "PYEXE="
py -3 -c "import sys; raise SystemExit(0 if sys.version_info[0]==3 else 1)" >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%p in ('py -3 -c "import sys; print(sys.executable)" 2^>nul') do call :pick_py "%%p"
)
if not defined PYEXE (
    for /f "delims=" %%p in ('where python 2^>nul') do call :pick_py "%%p"
)
if not defined PYEXE (
    echo [setup] no valid Python 3 interpreter found ^(WindowsApps stubs ignored^).
    goto :fail
)

"%PYEXE%" -m venv "%VENV%"
if errorlevel 1 goto :fail
rem Pin major versions: "same seed = identical output" only holds within one dependency set
"%VENV%\Scripts\python.exe" -m pip install -q --disable-pip-version-check "pillow>=10.1,<13" "numpy>=1.26,<3"
if errorlevel 1 goto :fail
rem handright pins pillow<11 in its metadata; --no-deps avoids it (works with pillow 12)
"%VENV%\Scripts\python.exe" -m pip install -q --disable-pip-version-check --no-deps "handright==8.2.0"
if errorlevel 1 goto :fail
goto :run

:pick_py
if defined PYEXE exit /b 0
echo "%~1" | findstr /i "WindowsApps" >nul
if not errorlevel 1 exit /b 0
"%~1" -c "import sys; raise SystemExit(0 if sys.version_info[0]==3 else 1)" >nul 2>nul
if not errorlevel 1 set "PYEXE=%~1"
exit /b 0

:fail
echo [setup] dependency install failed. Check network, or delete the venv folder and retry:
echo         %VENV%
if defined OLDCP chcp %OLDCP% >nul
exit /b 1

:run
set "TARGET=%DIR%handwrite_notes.py"
if "%~1"=="--check-confusions" set "TARGET=%DIR%check_confusions.py"
if "%~1"=="--contact-sheet" set "TARGET=%DIR%contact_sheet.py"
"%VENV%\Scripts\python.exe" -B "%TARGET%" %*
set "RC=%ERRORLEVEL%"
if defined OLDCP chcp %OLDCP% >nul
exit /b %RC%
