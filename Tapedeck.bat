@echo off
setlocal
title Tapedeck setup
cd /d "%~dp0"
if exist ".venv\ready.txt" goto run

echo.
echo  First run: setting up Tapedeck. This takes a few minutes.
echo.

set "PY="
call :check py -3
if not defined PY call :check python
if not defined PY call :check "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if defined PY goto have_python
echo  Installing Python 3.13...
winget install -e --id Python.Python.3.13 --scope user
call :check "%LOCALAPPDATA%\Programs\Python\Python313\python.exe"
if not defined PY call :check py -3
if defined PY goto have_python
echo.
echo  Python could not be installed automatically.
echo  Install Python 3.13 from https://www.python.org/downloads/ and run this again.
goto fail

:have_python
where ffmpeg >nul 2>nul
if not errorlevel 1 goto have_ffmpeg
if exist "%LOCALAPPDATA%\Microsoft\WinGet\Links\ffmpeg.exe" goto have_ffmpeg
if exist "%~dp0ffmpeg.exe" goto have_ffmpeg
echo  Installing FFmpeg...
winget install -e --id Gyan.FFmpeg

:have_ffmpeg
echo  Installing app components...
%PY% -m venv .venv
if errorlevel 1 goto fail
".venv\Scripts\python.exe" -m pip install --upgrade pip --quiet
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto fail
echo ok> ".venv\ready.txt"

:run
rem Running this file again repairs the shortcuts, for example after moving the folder.
set "TD=%~dp0"
powershell -NoProfile -Command "$d=$env:TD; $w=New-Object -ComObject WScript.Shell; foreach($f in 'Desktop','Programs'){ $s=$w.CreateShortcut((Join-Path ([Environment]::GetFolderPath($f)) 'Tapedeck.lnk')); $s.TargetPath=$d+'.venv\Scripts\pythonw.exe'; $s.Arguments='{0}{1}app.py{0}' -f [char]34,$d; $s.WorkingDirectory=$d; $s.IconLocation=$d+'assets\tapedeck.ico,0'; $s.Description='Download YouTube links as MP3 or MP4'; $s.Save() }"
if errorlevel 1 echo  Couldn't create the shortcuts. You can still start Tapedeck with this file.& pause
start "" ".venv\Scripts\pythonw.exe" app.py
exit /b 0

:fail
echo.
echo  Setup did not finish. The message above says why.
pause
exit /b 1

:check
%* -c "import sys; sys.exit(sys.version_info < (3, 11))" >nul 2>nul
if not errorlevel 1 set PY=%*
exit /b 0
