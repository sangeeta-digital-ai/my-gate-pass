@echo off
setlocal
title Gate Alert
cd /d "%~dp0"

rem  docker-start.bat           start Gate Alert (builds it the first time)
rem  docker-start.bat rebuild   build again after the program files change

where docker >nul 2>&1
if errorlevel 1 goto no_docker

docker info >nul 2>&1
if not errorlevel 1 goto docker_ready
echo Starting Docker Desktop. This can take a minute or two...
set "DD=%ProgramFiles%\Docker\Docker\Docker Desktop.exe"
if not exist "%DD%" set "DD=%LocalAppData%\Programs\DockerDesktop\Docker Desktop.exe"
if exist "%DD%" start "" "%DD%"
if not exist "%DD%" echo Please open Docker Desktop yourself. This window will wait.
set /a N=0
:wait_docker
set /a N+=1
if %N% GTR 60 goto docker_down
ping -n 4 127.0.0.1 >nul
docker info >nul 2>&1
if errorlevel 1 goto wait_docker

:docker_ready
set "HAVE="
if exist .env for /f "usebackq tokens=1,* delims==" %%A in (".env") do if "%%A"=="POSTGRES_PASSWORD" if not "%%B"=="" set "HAVE=1"
if defined HAVE goto have_env
rem  the backups folder appears when the database is first created; a new password would not open it
if exist backups goto env_lost
for /f %%P in ('powershell -NoProfile -Command "[guid]::NewGuid().ToString('N')"') do set "DBPASS=%%P"
if not defined DBPASS goto env_failed
>>.env echo.
>>.env echo POSTGRES_PASSWORD=%DBPASS%
:have_env
if /i "%~1"=="rebuild" goto build
docker image inspect gate-alert:postgres >nul 2>&1
if not errorlevel 1 goto up
:build
echo Building Gate Alert. The first time takes several minutes and needs internet...
docker compose build
if errorlevel 1 goto build_failed

:up
echo Starting Gate Alert...
docker compose up -d
if errorlevel 1 goto up_failed

echo Waiting for the web page...
set /a N=0
:wait_page
set /a N+=1
if %N% GTR 45 goto page_failed
ping -n 3 127.0.0.1 >nul
curl -s -f -o nul http://localhost:8080/login
if errorlevel 1 goto wait_page

echo.
echo Gate Alert is running: http://localhost:8080
echo.
docker compose logs --no-log-prefix gate 2>nul | findstr /c:"Login password"
if errorlevel 1 echo Use the login password you were given earlier.
echo.
echo Backup:        docker-backup.bat
echo Settings:      gate-data\config.yaml  (after editing, run: docker compose restart gate)
echo New password:  docker compose exec gate python app.py --reset-password
echo Stop:          docker compose down
echo.
echo You can close this window. Gate Alert keeps running in Docker.
start "" http://localhost:8080
pause
exit /b 0

:no_docker
echo Docker is not installed. Install Docker Desktop from docker.com, restart the PC, and try again.
goto failed
:env_lost
echo The .env file has lost its POSTGRES_PASSWORD line, but the database already uses that password.
echo Put back your saved copy of .env and try again.
goto failed
:env_failed
echo Could not create the database password file. Make a file named .env containing one line:
echo POSTGRES_PASSWORD=any-long-letters-and-numbers
goto failed
:docker_down
echo Docker did not start. Open Docker Desktop, wait until it shows "Engine running", and try again.
goto failed
:build_failed
echo The build failed. Check the internet connection, and see the error above.
goto failed
:up_failed
echo Gate Alert could not start. If the error mentions "port", another program is using 8080 or 5433.
goto failed
:page_failed
echo The page did not open in time. Last messages from the program:
docker compose logs --tail 30 gate
:failed
echo.
pause
exit /b 1
