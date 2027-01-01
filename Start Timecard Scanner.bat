@echo off
cd /d "%~dp0"
set "PY=C:\Users\admin\AppData\Local\Python\bin\python.exe"
if exist "%PY%" (
  "%PY%" app.py
) else (
  py -3 app.py
)
if errorlevel 1 pause
