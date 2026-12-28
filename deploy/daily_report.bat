@echo off
rem Writes the demo report and opens it. It only reads from Binance.
cd /d "%~dp0.."
set PY=python
if exist .venv\Scripts\python.exe set PY=.venv\Scripts\python.exe
%PY% -m bot.demo_report >> demo_report.log 2>&1
