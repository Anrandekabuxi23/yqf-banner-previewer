@echo off
setlocal EnableExtensions

rem ==========================================================
rem  set_yqf_default.bat
rem  Set YQFViewer.exe (final build 2026-11-29, in this folder)
rem  as the default app for .yqf files WITHOUT changing the icon.
rem
rem  Final build fixes:
rem    - vertical banners auto-fit the preview window
rem    - horizontal banners open directly in reading orientation
rem      (first frame waits ~1-2s for orientation detection,
rem       no more vertical-flash-then-rotate)
rem
rem  How it works:
rem    1. Find the ProgID that .yqf currently resolves to
rem       (UserChoice -> HKCU\Software\Classes -> HKCR).
rem    2. Rewrite ONLY that ProgID's shell\open\command.
rem       A foreign ProgID's DefaultIcon is never touched.
rem    3. If .yqf has no association yet, create one in
rem       HKCU (no admin needed) and pin the generic document
rem       icon (shell32.dll,0 - the same one Windows shows for
rem       unknown types) so the .yqf icon stays unchanged.
rem       NOTE: on Win10/11 a ProgID without DefaultIcon shows
rem       the HANDLER EXE's icon in Explorer, so pinning the
rem       generic icon explicitly is required.
rem
rem  Undo: run reg delete "HKCU\Software\Classes\<ProgID>"
rem        (only the command key we added) or re-associate
rem        with the original software.
rem ==========================================================

rem Locate YQFViewer.exe, in this order:
rem   1) %YQFVIEWER_EXE% (optional override, full path)
rem   2) same folder as this .bat
rem   3) a YQFViewer subfolder next to it (onedir layout)
rem   4) ..\bin\YQFViewer.exe (repository layout: tools\ + bin\)
rem On failure it prints everything it checked.
set "EXE=%YQFVIEWER_EXE%"
if defined EXE if not exist "%EXE%" set "EXE="
if not defined EXE if exist "%~dp0YQFViewer.exe" set "EXE=%~dp0YQFViewer.exe"
if not defined EXE if exist "%~dp0YQFViewer\YQFViewer.exe" set "EXE=%~dp0YQFViewer\YQFViewer.exe"
if not defined EXE if exist "%~dp0..\bin\YQFViewer.exe" set "EXE=%~dp0..\bin\YQFViewer.exe"
if not defined EXE (
    echo [ERROR] YQFViewer.exe not found. Paths checked:
    echo   1. %%YQFVIEWER_EXE%% = %YQFVIEWER_EXE%
    echo   2. %~dp0YQFViewer.exe
    echo   3. %~dp0YQFViewer\YQFViewer.exe
    echo   4. %~dp0..\bin\YQFViewer.exe
    echo Folder of this .bat: %~dp0
    echo Files in that folder:
    dir /b "%~dp0" 2>nul
    echo Move this .bat into the SAME folder as YQFViewer.exe and run again.
    pause
    exit /b 1
)
echo Using: %EXE%
echo.

set "PID="

rem --- 1) per-user choice (highest priority, hash-protected: we do NOT modify it) ---
for /f "tokens=2*" %%A in ('reg query "HKCU\Software\Microsoft\Windows\CurrentVersion\Explorer\FileExts\.yqf\UserChoice" /v ProgId 2^>nul ^| findstr /i "REG_SZ"') do set "PID=%%B"

rem --- 2) HKCU per-user classes ---
if not defined PID for /f "tokens=2*" %%A in ('reg query "HKCU\Software\Classes\.yqf" /ve 2^>nul ^| findstr /i "REG_SZ"') do set "PID=%%B"

rem --- 3) merged HKCR (usually from HKLM, e.g. the banner software) ---
if not defined PID for /f "tokens=2*" %%A in ('reg query "HKCR\.yqf" /ve 2^>nul ^| findstr /i "REG_SZ"') do set "PID=%%B"

if defined PID goto :reuse

echo No existing association for .yqf, creating a new one...
set "PID=YQFViewer.yqf"
rem NOTE: pin the generic document icon (what Windows shows for
rem       unknown types) - without it Explorer falls back to the
rem       handler exe's own icon on Win10/11.
reg add "HKCU\Software\Classes\YQFViewer.yqf" /ve /t REG_SZ /d "YQF Banner Print File" /f >nul
reg add "HKCU\Software\Classes\YQFViewer.yqf\shell\open\command" /ve /t REG_SZ /d "\"%EXE%\" \"%%1\"" /f >nul
reg add "HKCU\Software\Classes\YQFViewer.yqf\DefaultIcon" /ve /t REG_EXPAND_SZ /d "%SystemRoot%\System32\shell32.dll,0" /f >nul
reg add "HKCU\Software\Classes\.yqf" /ve /t REG_SZ /d "YQFViewer.yqf" /f >nul
goto :show

:reuse
echo Current ProgID: %PID%
rem Reuse the existing ProgID: replace ONLY its open command.
rem A foreign ProgID's DefaultIcon stays untouched.
reg add "HKCU\Software\Classes\%PID%\shell\open\command" /ve /t REG_SZ /d "\"%EXE%\" \"%%1\"" /f >nul
rem If the reused ProgID is the one this script created, make sure
rem the generic icon is pinned (idempotent, covers older runs).
if /i "%PID%"=="YQFViewer.yqf" reg add "HKCU\Software\Classes\%PID%\DefaultIcon" /ve /t REG_EXPAND_SZ /d "%SystemRoot%\System32\shell32.dll,0" /f >nul

:show
echo.
echo New open command:
reg query "HKCU\Software\Classes\%PID%\shell\open\command" /ve 2>nul | findstr /i "REG_SZ"
echo Refreshing the icon cache...
ie4uinit.exe -show >nul 2>&1
echo.
echo Done. Double-click a .yqf file to verify.
echo (If it still opens with the old app, right-click the file -
echo  Open with - Choose another app - select YQFViewer once.)
pause
endlocal
