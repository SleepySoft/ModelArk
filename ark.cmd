@echo off
rem ModelArk shortcut: same as .venv\Scripts\python.exe archive.py <args>
"%~dp0.venv\Scripts\python.exe" "%~dp0archive.py" %*
