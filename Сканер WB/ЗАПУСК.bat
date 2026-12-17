@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

rem Программа лежит в подпапке (обычно «механизм»). Ищем её по файлу wb_scanner.py,
rem а не по имени папки: переименуют папку — запуск не сломается.
set "DIR="
for /d %%D in ("%~dp0*") do if not defined DIR if exist "%%~fD\wb_scanner.py" set "DIR=%%~fD"
if not defined DIR if exist "%~dp0wb_scanner.py" set "DIR=%~dp0"
if not defined DIR goto :nofiles
cd /d "%DIR%"

set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY (python -c "import sys" >nul 2>nul && set "PY=python")
if not defined PY (python3 -c "import sys" >nul 2>nul && set "PY=python3")
if not defined PY (
  echo.
  echo Не найден Python 3. Поставьте Python 3.8 или новее с python.org
  echo и при установке отметьте галочку "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

if "%~1"=="" (
  rem Пары прошлых смен уходят в архив data/сессии, сегодняшние остаются:
  rem иначе вчерашние заказы (уже не на сборке) мешают отправке в WB.
  if exist "wb_service.py" %PY% wb_service.py clean
  %PY% wb_scanner.py --web
) else (
  %PY% wb_scanner.py %*
)
if errorlevel 1 pause
goto :done

:nofiles
echo.
echo Не нашёл wb_scanner.py рядом с этим файлом.
echo Папка «механизм» должна лежать рядом с ЗАПУСК.bat — распакуйте архив заново
echo в отдельную папку целиком и запустите ЗАПУСК.bat оттуда.
echo.
pause

:done
endlocal
exit /b 0
