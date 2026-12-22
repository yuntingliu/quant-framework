@echo off
setlocal
cd /d "%~dp0"
set "PYTHONUTF8=1"
if not exist ".venv\Scripts\python.exe" (
  python -m venv .venv
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" -c "import alphalab,libcst,rqdatac,pandas,pyarrow; from importlib.metadata import version; from packaging.version import Version; assert Version('3.4') <= Version(version('rqdatac')) < Version('4')" >nul 2>&1
if errorlevel 1 (
  ".venv\Scripts\python.exe" -m pip install -e ".[app,rq]"
  if errorlevel 1 goto failed
)
".venv\Scripts\python.exe" scripts\verify_ricequant_plan.py %*
if errorlevel 1 goto failed
pause
exit /b 0
:failed
echo Verification did not finish successfully. See the message above.
pause
exit /b 1
