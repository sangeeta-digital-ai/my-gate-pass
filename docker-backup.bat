@echo off
setlocal
cd /d "%~dp0"
rem  Saves the database to backups\gate-DATE.dump (Gate Alert must be running)
for /f %%T in ('powershell -NoProfile -Command "Get-Date -Format yyyyMMdd-HHmmss"') do set "T=%%T"
if not defined T set "T=latest"
if not exist backups mkdir backups
docker compose exec -T db pg_dump -U gate -d gate -Fc -f /backups/gate-%T%.dump
if errorlevel 1 goto failed
echo Saved backups\gate-%T%.dump
echo Photos and settings are in the gate-data folder. Copy both folders, and the .env file, somewhere safe.
pause
exit /b 0
:failed
echo Backup failed. Start Gate Alert with docker-start.bat and try again.
pause
exit /b 1
