@echo off
title Gate Alert - laptop camera
cd /d "%~dp0"
rem  laptop-camera.bat      built-in camera
rem  laptop-camera.bat 1    second camera, such as a USB webcam
if exist camera-venv\ready.txt goto run
echo Preparing the camera helper. This is needed only once...
py -3 -m venv camera-venv 2>nul || python -m venv camera-venv
if errorlevel 1 goto failed
camera-venv\Scripts\python -m pip install -q opencv-python-headless
if errorlevel 1 goto failed
echo ok>camera-venv\ready.txt
:run
camera-venv\Scripts\python laptop-camera.py %*
pause
exit /b
:failed
echo Could not prepare the helper. Check the internet connection and that Python is installed.
pause
exit /b 1
