@echo off
setlocal
cd /d "%~dp0"
set "PY=C:\Users\admin\AppData\Local\Python\bin\python.exe"
if not exist "%PY%" set "PY=py -3"
%PY% -m PyInstaller --noconfirm --clean TimecardScanner.spec
if errorlevel 1 (
  echo Build failed.
  pause
  exit /b 1
)
echo.
echo Built dist\TimecardScanner\TimecardScanner.exe
pause
