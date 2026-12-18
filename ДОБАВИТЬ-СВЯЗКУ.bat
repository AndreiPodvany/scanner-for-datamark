@echo off
chcp 65001 >nul
setlocal
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8
cd /d "%~dp0"

rem Связка товаров по QR заказа WB (с нуля):
rem   1. Сканируете QR / штрихкод ЗАКАЗА WB со стикера (номер заказа или barcode стикера).
rem      ШК товара (13 цифр) сканировать НЕ надо: сканер его не читает.
rem   2. Программа через WB API смотрит, какой товар в этом заказе (его ШК).
rem   3. Сканируете DataMatrix.
rem   4. Если GTIN из DataMatrix не равен ШК товара из заказа — связка насильно
rem      пишется в config.json (ключ "aliases"): ШК товара -> GTIN из DataMatrix.
rem Основная программа не меняется: работу делает wb_service.py alias.

set "PY="
py -3 -c "import sys" >nul 2>nul && set "PY=py -3"
if not defined PY (python -c "import sys" >nul 2>nul && set "PY=python")
if not defined PY (python3 -c "import sys" >nul 2>nul && set "PY=python3")
if not defined PY (
  echo.
  echo Не найден Python 3. Поставьте Python 3.8 или новее с python.org
  echo и при установке отметьте "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

%PY% wb_service.py alias
if errorlevel 1 pause
endlocal
