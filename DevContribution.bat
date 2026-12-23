@echo off
title DevContribution
cd /d "%~dp0"
set "PY=py -3"
%PY% --version >nul 2>&1 && goto run
set "PY=python"
%PY% --version >nul 2>&1 && goto run
set "PY="
for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python3*") do if exist "%%D\python.exe" set PY="%%D\python.exe"
if defined PY goto run
echo Python is not installed on this computer.
choice /m "Install Python 3.13 now with winget"
if errorlevel 2 exit /b 1
winget install --id Python.Python.3.13 -e --scope user
echo.
echo When the installation has finished, start this file again.
pause
exit /b
:run
%PY% dev_contribution.py
if errorlevel 1 pause
