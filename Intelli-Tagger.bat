@ECHO OFF
REM BFCPEOPTIONSTART
REM Advanced BAT to EXE Converter www.BatToExeConverter.com
REM BFCPEEXE=D:\Intelli-Tagger Suite\Intelli-Tagger.exe
REM BFCPEICON=D:\Intelli-Tagger Suite\Intelli-Tagger.ico
REM BFCPEICONINDEX=1
REM BFCPEEMBEDDISPLAY=0
REM BFCPEEMBEDDELETE=1
REM BFCPEADMINEXE=0
REM BFCPEINVISEXE=1
REM BFCPEVERINCLUDE=1
REM BFCPEVERVERSION=2.0.1.0
REM BFCPEVERPRODUCT=Intelli-Tagger Studio
REM BFCPEVERDESC=Music management for Serious Collectors
REM BFCPEVERCOMPANY=Your Company
REM BFCPEVERCOPYRIGHT=Copyright Info
REM BFCPEWINDOWCENTER=1
REM BFCPEDISABLEQE=0
REM BFCPEWINDOWHEIGHT=30
REM BFCPEWINDOWWIDTH=120
REM BFCPEWTITLE=Intelli-Tagger Suite
REM BFCPEOPTIONEND
@echo off
TITLE Intelli-Tagger Studio Launcher
COLOR 06

:: 1. Navigate to the project root
echo [SYSTEM] Moving to Intelli-Tagger Suite...
cd /d "D:\Intelli-Tagger Suite"

:: 2. Activate the Virtual Environment
echo [SYSTEM] Activating Sandbox...
call "venv\Scripts\activate.bat"

:: 3. Launch the Server and UI
echo [SYSTEM] Starting Intelli-Tagger Studio Server Engine...
echo.
:: Updated to run app.py from root
python ui\app.py

:: 4. Keep window open if it crashes so we can see why
if %ERRORLEVEL% NEQ 0 (
    echo.
    echo [ERROR] Intelli-Tagger Studio closed unexpectedly.
    pause
)
deactivate