@ECHO OFF
REM BFCPEOPTIONSTART
REM Advanced BAT to EXE Converter www.BatToExeConverter.com
REM BFCPEEXE=D:\MetaForge Suite\MetaForge.exe
REM BFCPEICON=D:\MetaForge Suite\MetaForge.ico
REM BFCPEICONINDEX=1
REM BFCPEEMBEDDISPLAY=0
REM BFCPEEMBEDDELETE=1
REM BFCPEADMINEXE=0
REM BFCPEINVISEXE=1
REM BFCPEVERINCLUDE=1
REM BFCPEVERVERSION=0.5.0.0
REM BFCPEVERPRODUCT=MetaForge Suite
REM BFCPEVERDESC=MetaForge Suite
REM BFCPEVERCOMPANY=Your Company
REM BFCPEVERCOPYRIGHT=Copyright Info
REM BFCPEWINDOWCENTER=1
REM BFCPEDISABLEQE=0
REM BFCPEWINDOWHEIGHT=30
REM BFCPEWINDOWWIDTH=120
REM BFCPEWTITLE=MetaForge Suite
REM BFCPEOPTIONEND
@echo off
TITLE Intelli-Tagger Studio Launcher
COLOR 06

:: 1. Navigate to the project root
echo [SYSTEM] Moving to MetaForge Suite...
cd /d "D:\MetaForge Suite"

:: 2. Activate the Virtual Environment
echo [SYSTEM] Activating Sandbox...
call "venv\Scripts\activate.bat"

:: 3. Launch the Server and UI
echo [SYSTEM] Starting MetaForge Server Engine...
echo.
:: Updated to run app.py from root
python ui\app.py

:: 4. Keep window open if it crashes so we can see why
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] MetaForge closed unexpectedly.
    pause
)
deactivate