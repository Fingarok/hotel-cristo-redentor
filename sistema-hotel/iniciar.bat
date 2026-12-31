@echo off
title Sistema do hotel
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (py -3 servidor.py) else (python servidor.py)
if errorlevel 1 (
  echo.
  echo Nao foi possivel abrir o sistema. Confira se o Python esta instalado: veja o LEIAME.txt
  pause
)
