@echo off
cd /d "%~dp0"
if not exist venv ( py -3 -m venv venv || python -m venv venv )
venv\Scripts\python -m pip install -q -r requirements.txt || goto fail
venv\Scripts\python app.py %*
:fail
pause
