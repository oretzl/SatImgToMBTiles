@echo off
rem Start script for satimg2mbtiles.py (wraps run.ps1).
rem Double-click to convert source.jpg\ -> output\source.jpg.mbtiles, or pass options, e.g.:
rem   run.bat --per-folder --src-crs EPSG:31259          (one file per subfolder of source.jpg)
rem   run.bat -i D:\Ortho\Weiden_am_See -o D:\Maps --src-crs EPSG:31259 --maxzoom 19
setlocal
set "NOARGS="
if "%~1"=="" set "NOARGS=1"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0run.ps1" %*
set "RC=%ERRORLEVEL%"
rem Keep the window open when started by double-click from Explorer
rem (Explorer passes no arguments and starts cmd with /c).
if defined NOARGS (echo %CMDCMDLINE% | find /i "/c" >nul && (echo. & pause))
exit /b %RC%
