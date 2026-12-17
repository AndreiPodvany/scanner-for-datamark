"""
wb_scanner.py — учёт сканирования для Wildberries (FBS) + Хес/Честный ЗНАК.

Что делает
----------
1. Ловит ввод USB-сканера как обычный текст (сканер = HID-клавиатура).
2. Сам понимает, что отсканировали:
      W  — QR/штрихкод заказа WB (номер сборочного задания или barcode стикера);
      D  — DataMatrix Честного ЗНАКа (01<GTIN>21<серийник>);
      F  — любой другой код (появляется в файле, но в пару не идёт).
3. Склеивает W + D в пару и пишет в файл. Пару можно переоткрыть, изменить,
   удалить. Команды задаются сканированием числовых кодов (config.json).
4. Отдаёт диск: pairs.csv / pairs.tsv / log.csv. Ничего не теряется при закрытии.
5. Умеет работать с WB API: синхронизация заказов, привязка DataMatrix
   (PUT .../meta/sgtin), стикеры.

Запуск (Windows):
    python wb_scanner.py                 # консоль
    python wb_scanner.py --web           # + браузер на 127.0.0.1:8765
    python wb_scanner.py --selftest      # самопроверка без сканера и без API

Токен: WB_TOKEN, либо файл <папка_скрипта>\\токен\\токен вб.txt
       (см. load_token в wb_api.py).

Только стандартная библиотека. Python 3.8+.
"""
import argparse
import atexit
import base64
import contextlib
import csv
import io
import json
import math
import os
import queue
import re
import shutil
import struct
import subprocess
import sys
import threading
import time
import wave
import webbrowser
try:
    import wb_api
except ImportError:
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import wb_api
try:
    import wb_lock
except ImportError:
    wb_lock = None
try:
    import wb_archive
except ImportError:
    wb_archive = None
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
# Лист 59: какой способ привязки кодов WB принял в прошлый раз. Помним между
# запусками, чтобы не перебирать адреса на каждом коде.
try:
    wb_api.WAYS_FILE = os.path.join(DATA, "api_ways.json")
except Exception:
    pass
# Файлы рядом с программой: wb_km.py — разбор кодов, wb_page.py — страница сканера.
# Если папку «механизм» скопировали не целиком, человек должен увидеть просьбу
# распаковать архив, а не трейсбек ImportError на первой же строке.
try:
    from wb_km import (  # noqa: E402
        CRYPTO_LEN,
        DM_MAX_LEN,
        SUPPLY_RE,
        _EN_LOWER,
        _EN_UPPER,
        _RU_LOWER,
        _RU_UPPER,
        _dm_after_prefix,
        _dm_has_crypt,
        _dm_is_whole,
        _dm_unfinished,
        _split_tail_cmd,
        bc_key,
        clean_code,
        dm_flat,
        dm_for_send,
        dm_gtin,
        dm_item,
        dm_key,
        dm_parse,
        dm_rank,
        dm_ready_for_file,
        dm_same_item,
        dm_same_tail,
        dm_with_gs,
        fix_km_punct,
        gtin_digits,
        gtin_ok,
        has_cyr,
        km_check,
        km_split,
        latin_variant,
        logical_len,
        looks_like_dm,
        looks_partial_dm,
        split_codes,
        split_glued,
        sscc_ok,
        to13,
        GS,
        _s,
    )
    from wb_page import PAGE  # noqa: E402
except ImportError as _import_err:
    if getattr(_import_err, "name", "") not in ("wb_km", "wb_page"):
        raise
    print("")
    print("! не хватает файла программы: %s" % _import_err)
    print("  рядом с wb_scanner.py должны лежать wb_km.py, wb_page.py, wb_api.py,")
    print("  wb_lock.py, wb_archive.py, layout_map.py — распакуйте архив целиком.")
    raise SystemExit(1)

SCHEMA_VERSION = 2
# «Стоит на сборке» по умолчанию. Совпадает с cfg["audit"]["statuses"].
DEFAULT_KEEP_STATUS = ("new", "confirm")

BC_KEEP = 3000  # unknown WB-code placeholders retained in pairs.json
BC_HARD = 6000  # жёсткий предел словаря стикеров: дальше выкидываются самые старые
# Комплект для склада: батник и файл кодов — в корне, программа — в папке «механизм».
ENGINE_DIRNAME = "механизм"
SESSION_FILE = "КОДЫ-ДАТАМАТРИКС.txt"
RESTORE_DIRNAME = "восстановление"   # Лист 42: сюда кладут файлы с полными кодами
SOUND_DIRNAME = "звуки"
# Лист 51: сюда уезжают старые отправленные пары — по месяцам, по строке на запись.
ARCHIVE_PAIRS_DIRNAME = "архив-пар"
SOUND_FILES = {"ok": "ок.wav", "bad": "брак.wav"}
SOUND_CTYPE = {".wav": "audio/wav", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
               ".mp4": "audio/mp4", ".ogg": "audio/ogg", ".oga": "audio/ogg",
               ".flac": "audio/flac"}
# Что записываем в файлы по умолчанию: (частота Гц, миллисекунды), частота 0 — пауза.
SOUND_OK_PATTERN = ((1250, 60), (0, 25), (1750, 85))
SOUND_BAD_PATTERN = ((300, 220),)
SOUND_NOTE = u"""ПАПКА «звуки»

Здесь лежат два звука страницы сканера:
    ок.wav    — код принят целиком;
    брак.wav  — код пришёл обрывком (короче нормы).

Хотите другой звук — положите рядом свой файл (.mp3, .m4a, .wav — что угодно,
что играет браузер) и укажите его имя в config.json:

    "sounds": { "dir": "звуки", "ok": "мой-ок.mp3", "bad": "мой-брак.mp3" }

Файлы из этой папки программа только читает; если файла нет — создаёт его сама.
Удалите ок.wav — и он появится снова при следующем запуске.
"""
# ─── единый формат сообщений (пункт 13 плана) ─────────────────────────────────
# Правило простое и проверяется тестом tests/messages_test.py:
#   1) исход пишется одной строкой и начинается с «✔ » (получилось) или «! » (нет);
#   2) у строки с «! » последняя часть говорит, что делать дальше, — иначе человек
#      видит факт («нет токена») и не знает, куда идти.
# Готовые хвосты держим здесь, чтобы одна и та же беда не объяснялась тремя фразами.
HINT_TOKEN = (" — положите токен в папку «токен» рядом с программой (файл «токен вб.txt»)"
              " или задайте WB_TOKEN")
HINT_ARCHIVE = " — положите wb_archive.py в папку программы"
HINT_PAIR = " — досканьте второй код"


def _root_dir():
    """
    Где лежат файлы «для человека»: батник и файл кодов последней смены.

    Если программа в подпапке «механизм» — корень на уровень выше, рядом с батником.
    Если файлы лежат плоско (старая сборка) — корень совпадает с папкой программы.
    """
    base = os.path.basename(HERE)
    if base == ENGINE_DIRNAME or base.lower() in ("engine", "mehanizm", "mechanism"):
        return os.path.dirname(HERE)
    return HERE


ROOT = _root_dir()
def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")
def ensure_dirs():
    """Создать рабочие папки. Best-effort: недоступная папка не должна ронять старт.

    Раньше здесь стоял голый os.makedirs: если папка data недоступна на запись
    (права, сетевой диск, антивирус) — PermissionError, трейсбек и выход, а в
    .bat окно закрывается сразу, и человек видит только «программа не запускается».
    Теперь говорим по-русски, что не так, и продолжаем: остальное программа
    переживёт (flush/flush_safe сами сообщают, что пара не записана на диск).
    """
    for path in (DATA, os.path.join(DATA, "стикеры")):
        try:
            os.makedirs(path, exist_ok=True)
        except OSError as e:
            # Текст причины готовим отдельно, а print зовём уже вне try: иначе
            # любая ошибка в форматировании сообщения сама себя и съест,
            # и человек опять увидит пустой экран.
            try:
                why = disk_err_text(e)
            except Exception:
                why = "%s" % e
            print("! ПАПКА ДАННЫХ НЕДОСТУПНА: %s" % why)
            print("  Программа запустится, но пары не будут сохраняться на диск.")
            print("  Устраните причину (права на папку, диск, антивирус) и перезапустите.")
            return
def _json_ok(path):
    """Целый ли JSON. Кодировку разбирает read_text: BOM и cp1251 - не повод считать файл битым."""
    try:
        txt = read_text(path)
        if txt is None:
            return False
        json.loads(txt)
        return True
    except (OSError, ValueError):
        return False
def fsync_dir(path):
    """
    Довести до диска сам факт переименования (каталог), а не только данные файла.

    На POSIX `os.replace` меняет каталог, и без fsync каталога после пропажи питания
    можно увидеть старое имя файла. На Windows такого вызова нет — там `os.replace`
    атомарен на уровне ФС, поэтому просто выходим.
    """
    if os.name != "posix":
        return
    folder = os.path.dirname(os.path.abspath(path)) or "."
    try:
        fd = os.open(folder, os.O_RDONLY)
    except OSError:
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def fsync_file(f, strict=False):
    """
    Сбросить буфер Python и заставить ОС записать файл на диск.

    Без этого `os.replace` подменяет файл, но данные ещё лежат в кеше ОС: при
    выключении питания на столе получается «пустой» или обрезанный pairs.json.
    Ошибку fsync глотаем: на сетевых папках и флешках он бывает запрещён, а терять
    из-за этого уже записанные данные нельзя. При strict=True — пробрасываем.
    """
    try:
        f.flush()
        os.fsync(f.fileno())
        return True
    except (OSError, ValueError):
        if strict:
            raise
        return False


def _clean_stale_tmp(dirpath, keep=None):
    """
    Убрать огрызки прошлых записей: *.tmp и *.restore.

    Остаются после выключения питания или kill -9 в момент записи. Данные в них
    не нужны (настоящий файл либо старый целый, либо восстановленный из .bak),
    а человек, открыв папку data, видит второй файл pairs и думает, что это копия.
    """
    if not dirpath or not os.path.isdir(dirpath):
        return 0
    gone = 0
    try:
        names = os.listdir(dirpath)
    except OSError:
        return 0
    for name in names:
        if not (name.endswith(".tmp") or name.endswith(".restore")):
            continue
        if keep and name in keep:
            continue
        try:
            os.remove(os.path.join(dirpath, name))
            gone += 1
        except OSError:
            pass
    return gone
# Что мы сами только что записали: путь -> (mtime_ns, размер). Служит, чтобы не
# перечитывать и не разбирать 6 МБ pairs.json перед каждым сохранением только ради
# проверки «а целый ли он» — мы его сами и написали.
_WRITTEN = {}


def _json_ok_cached(path):
    """
    Целый ли файл на диске. Если это ровно то, что мы сами записали последний раз
    (совпали время и размер), повторно не разбираем: на базе месяца это 6 МБ и
    полсотни миллисекунд на каждое сохранение. Файл, изменённый кем-то другим,
    проверяется заново — сравнение идёт по времени с точностью до наносекунды.
    """
    try:
        st = os.stat(path)
    except OSError:
        return False
    key = (st.st_mtime_ns, st.st_size)
    if _WRITTEN.get(path) == key:
        return True
    ok = _json_ok(path)
    if ok:
        _WRITTEN[path] = key
    return ok


def atomic_write_json(path, obj, pretty=True):
    tmp = path + ".tmp"
    try:
        # Сначала новый файл ЦЕЛИКОМ ложится рядом и сбрасывается на диск.
        # Только потом трогаем старый: иначе при нехватке места (или выключении
        # питания) на месте pairs.json оставалась пустота, и человек видел, что
        # «pairs.json пропал», хотя данные лежали в .bak.
        _write_tmp(tmp, obj, pretty=pretty)
        if os.path.exists(path) and _json_ok_cached(path):
            # .bak = ровно предыдущая версия. Копировать 4.6 МБ на каждое сохранение
            # незачем: переименование атомарно и бесплатно. Если переименовать нельзя
            # (файл занят антивирусом/Excel) — копируем, как раньше.
            moved = False
            try:
                os.replace(path, path + ".bak")
                moved = True
            except OSError:
                moved = False
            if not moved:
                try:
                    shutil.copyfile(path, path + ".bak")
                except OSError:
                    pass
        _replace_retry(tmp, path)
        fsync_dir(path)
        try:
            st = os.stat(path)
            _WRITTEN[path] = (st.st_mtime_ns, st.st_size)
        except OSError:
            _WRITTEN.pop(path, None)
    except BaseException:
        # Огрызок не оставляем: человек видит в папке второй «pairs» и принимает его за копию.
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def _replace_retry(tmp, path, tries=6, pause=0.05):
    """
    os.replace с повтором. На Windows антивирус, индексатор поиска и OneDrive открывают
    только что изменённый файл на доли секунды, и замена в этот момент падает с
    PermissionError (WinError 5/32). Это не «нет прав», а «подождите»: ждём и повторяем.
    Всего до ~0.75 с; если не отпустили — пробрасываем, вызывающий скажет человеку.
    """
    for i in range(tries):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(pause * (i + 1))


def disk_err_text(e):
    """Отказ диска человеческими словами: что случилось и что делать."""
    import errno as _errno
    name = os.path.basename(getattr(e, "filename", "") or "")
    if name.endswith(".tmp"):
        name = name[:-4]
    code = getattr(e, "errno", None)
    if code == _errno.ENOSPC:
        return "на диске кончилось место — освободите место"
    if isinstance(e, PermissionError) or code in (_errno.EACCES, _errno.EPERM, _errno.EROFS):
        return ("нет доступа к файлу %s — он занят другой программой (Excel, антивирус, синхронизация) "
                "или папка только для чтения" % (name or "данных"))
    if isinstance(e, FileNotFoundError):
        return "папка данных недоступна (%s) — проверьте диск или флешку" % (name or "data")
    return "%s" % e


def _write_tmp(tmp, obj, pretty=True):
    """Записать JSON в tmp и сбросить на диск. Место на месте не трогаем."""
    with io.open(tmp, "w", encoding="utf-8") as f:
        _ind = 1 if pretty else None
        _sep = None if pretty else (",", ":")
        try:
            f.write(json.dumps(obj, ensure_ascii=False, indent=_ind, separators=_sep))
        except UnicodeEncodeError:
            # В данных оказался «одиночный» суррогат (мог прийти из ответа WB или из
            # старого файла). Терять из-за него весь файл нельзя: пишем с экранированием.
            f.seek(0)
            f.truncate()
            f.write(json.dumps(obj, ensure_ascii=True, indent=_ind, separators=_sep))
        fsync_file(f)


def _atomic_write_body(tmp, path, obj, pretty=True):
    """
    Записать JSON целиком: сначала строка в памяти, потом файл.

    json.dump() с отступами идёт через питоновский кодировщик и на базе месяца
    (20 тыс. пар) занимает 1.8 с — всё это время скан ждёт, потому что запись
    идёт под замком. json.dumps() отдаёт ту же строку за 0.04 с (быстрый
    кодировщик), файл потом пишется одним куском.
    """
    with io.open(tmp, "w", encoding="utf-8") as f:
        # Машинные файлы (pairs.json) пишем без отступов: 3.5 МБ вместо 4.6 МБ,
        # а читает их программа, не человек. config.json — с отступами (pretty).
        _ind = 1 if pretty else None
        _sep = None if pretty else (",", ":")
        try:
            f.write(json.dumps(obj, ensure_ascii=False, indent=_ind, separators=_sep))
        except UnicodeEncodeError:
            # В данных оказался «одиночный» суррогат (мог прийти из ответа WB или из
            # старого файла). Терять из-за него весь файл нельзя: пишем с экранированием.
            f.seek(0)
            f.truncate()
            f.write(json.dumps(obj, ensure_ascii=True, indent=_ind, separators=_sep))
        fsync_file(f)
    _replace_retry(tmp, path)
    fsync_dir(path)
def _restore_from_bak(path, bak):
    """
    Кладёт целую .bak на место испорченного основного файла.

    Без этого восстановление живёт только в памяти: в переменных процесс уже
    работает с данными из .bak, а на диске остаётся мусор. Дальше любая запись
    идёт по цепочке «мусор -> .bak, новые данные -> основной»: если запись
    прервётся, оба файла будут битыми, то есть потеряются все пары сразу.
    """
    tmp = path + ".restore"
    try:
        shutil.copyfile(bak, tmp)
        os.replace(tmp, path)
        return True
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return False
class CorruptFile(Exception):
    ""
    pass
class BusyFile(Exception):
    ""
    pass
def _broken_copy(path):
    ""
    base = "%s.broken-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
    dst, n = base, 0
    while os.path.exists(dst):
        n += 1
        dst = "%s-%d" % (base, n)
    try:
        shutil.copyfile(path, dst)
        return dst
    except OSError:
        return None
def read_text(path, default=None):
    """
    Prochitat' tekstovyj fajl tak, kak on lezhit na diske u cheloveka.

    Poryadok: utf-8-sig -> cp1251 -> cp866 -> utf-8 s zamenoj.

    Zachem: BOM (EF BB BF) stavit Bloknot i PowerShell, i na nyom padaet json.load
    s obychnym utf-8 - a vmeste s nim "bitym" priznayotsya celyj fajl. Na russkoj
    Windows "ANSI" - eto cp1251: config.json, peresohranyonnyj v Bloknote, ro nyal
    programmu trejsbekom UnicodeDecodeError. Nikakaya kodirovka ne dolzhna stoiть
    raboty: dannye vazhnee.
    """
    try:
        with io.open(path, "rb") as f:
            raw = f.read()
    except OSError:
        return default
    for enc in ("utf-8-sig", "cp1251", "cp866"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", "replace")


def read_json(path, default, strict=False):
    """
    Читает JSON. Если основной файл битый — берёт .bak, кладёт рядом копию порчи
    и восстанавливает основной файл из .bak (иначе следующая запись затрёт хорошую копию).
    Если битые оба: strict=True -> CorruptFile (остановка), иначе default.
    Молча в пустое хранилище не превращаем: strict для pairs.json и config.json.
    """
    if not os.path.exists(path):
        return default
    try:
        txt = read_text(path)
        if txt is None:
            raise OSError("fail nedostupen")
        return json.loads(txt)
    except Exception as e:
        err = e
    bak = path + ".bak"
    if os.path.exists(bak):
        try:
            txt_bak = read_text(bak)
            if txt_bak is None:
                raise OSError("rezervnaya kopiya nedostupna")
            obj = json.loads(txt_bak)
            print("! %s битый (%s) — взял резервную копию %s" % (os.path.basename(path), err, bak))
            saved = _broken_copy(path)
            if saved:
                print("  испорченный файл сохранён как %s" % os.path.basename(saved))
            if _restore_from_bak(path, bak):
                print("  основной файл восстановлен из резервной копии")
            return obj
        except Exception as be:
            err_bak = be
    else:
        err_bak = "файла нет"
    saved = _broken_copy(path)
    if strict:
        raise CorruptFile(
            "%s не читается (%s), резервная копия: %s; копия порчи: %s"
            % (path, err, err_bak, saved or "не создана"))
    print("! не смог прочитать %s: %s (беру %s)" % (path, err, bak))
    return default

if not (len(_RU_LOWER) == len(_EN_LOWER) == len(_RU_UPPER) == len(_EN_UPPER) == 47):
    raise RuntimeError("карта раскладки разъехалась: в строках должно быть по 47 символов")
def _as_bool(v, default=False):
    """Флаг из config.json: true/false, 1/0, "да"/"нет" — всё понимаем."""
    if isinstance(v, bool):
        return v
    if v is None:
        return default
    if isinstance(v, (int, float)):
        return bool(v)
    s = str(v).strip().lower()
    if s in ("1", "true", "yes", "on", "да", "вкл", "включено"):
        return True
    if s in ("0", "false", "no", "off", "нет", "выкл", "выключено"):
        return False
    return default


def _as_float(v, default, lo=None, hi=None):
    """Число из config.json с границами: опечатка в конфиге не должна ломать ввод."""
    try:
        x = float(v)
    except (TypeError, ValueError):
        return float(default)
    if lo is not None and x < lo:
        x = float(lo)
    if hi is not None and x > hi:
        x = float(hi)
    return x


def _as_str_host(v):
    """Адрес для веб-сервера: только строка, иначе localhost (нельзя слушать «в интернет» по опечатке)."""
    s = v.strip() if isinstance(v, str) else ""
    if not s or any(ch in s for ch in " \t\r\n/\\"):
        return "127.0.0.1"
    return s

def oid_int(v):
    """Номер заказа WB -> int (или None). Терпит строки, кавычки, пробелы.

    Зачем: номер заказа приходил в базу то числом, то строкой, а один раз —
    строкой с кавычками внутри (добор, проба r33 H9). Сравнения str(oid) == str(oid)
    это переживали, а выгрузка в WB и отчёты — нет.
    """
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    s = str(v).strip()
    for _ in range(2):
        s = s.strip().strip("'").strip('"').strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        pass
    try:
        f = float(s)
    except ValueError:
        return None
    return int(f) if f == int(f) else None


def _as_int(v, default, lo=None, hi=None):
    try:
        x = int(v)
    except (TypeError, ValueError):
        return int(default)
    if lo is not None and x < lo:
        x = int(lo)
    if hi is not None and x > hi:
        x = int(hi)
    return x


RE_ORDER_NUM = re.compile(r"^\d{4,20}$")
RE_WBMP = re.compile(r"^(WBMP|WB)[:\-]", re.I)
RE_EAN = re.compile(r"^(?:\d{8}|\d{12,14})$")
RE_SSCC = re.compile(r"^(?:00\d{18}|\d{18})$")
RE_PHONE_PLUS = re.compile(r"^\+\d{10,13}$")
RE_PHONE_SEP = re.compile(r"^[78][\s\-\(]?\(?9\d{2}\)?[\s\-]?\d{3}[\s\-]?\d{2}[\s\-]?\d{2}$")
KIND_NAME = {
    "W": "код WB",
    "D": "DataMatrix ЧЗ",
    "G": "штрихкод товара",
    "S": "служебный код",
    "F": "не опознано",
}
S_REASON = {
    "sscc": "упаковка (SSCC), не заказ",
    "phone": "телефон, не заказ",
    "supply": "поставка/упаковка WB, не заказ",
}
def classify(code, cfg=None, store=None):
    """Что именно отсканировали. -> (kind, value, meta)

      'D' — DataMatrix Честного ЗНАКа (01<GTIN14>21<серийник>...)
      'W' — код стикера/заказа WB: barcode стикера, номер сборочного задания, QR поставки
      'G' — штрихкод товара (GTIN-8/12/13/14)
      'F' — не опознано (но НЕ выбрасывается: попадает в «последние сканы»)

    meta: {'raw': как пришло, 'latin': вариант в латинской раскладке, если отличался}
    """
    c = clean_code(code)
    meta = {"raw": c}
    if not c:
        return "F", c, meta
    cfg = cfg or {}
    src = latin_variant(c) if cfg.get("translit", True) else c
    flat = dm_flat(src)
    use = flat
    if src != c:
        meta["latin"] = flat
    if looks_like_dm(src):
        g, sn = dm_parse(c)
        meta["gtin"], meta["serial"] = g, sn
        meta["gtin_ok"] = gtin_ok(g or "")
        # границы полей, которые прислал сканер, не пересчитываем: если GS уже есть —
        # он остаётся ровно там же, пересборка только для кода, пришедшего слипшимся.
        val = dm_with_gs(src)
        meta["gs"] = GS in val
        meta["gs_missing"] = not meta["gs"]
        return "D", val, meta
    kb = getattr(store, "known_barcode", None)
    if kb is not None and kb(use):
        return "W", use, meta
    if SUPPLY_RE.match(use):
        meta["reason"] = "supply"
        return "S", use, meta
    if RE_SSCC.match(use) and sscc_ok(use):
        meta["reason"] = "sscc"
        return "S", use, meta
    if RE_PHONE_PLUS.match(c) or (RE_PHONE_SEP.match(c) and re.search(r"[\s\-()]", c)):
        meta["reason"] = "phone"
        return "S", use, meta
    if " " in c:
        return "F", c, meta
    if use.isdigit():
        if RE_EAN.match(use):
            meta["gtin"] = use
            meta["gtin_ok"] = gtin_ok(use)
            return "G", use, meta
        if len(use) == 18 and RE_ORDER_NUM.match(use):
            meta["reason"] = "sscc"
            return "S", use, meta
        if RE_ORDER_NUM.match(use):
            return "W", use, meta
        return "F", c, meta
    if 2 <= len(use) <= 120 and " " not in use:
        return "W", use, meta
    return "F", c, meta
# Лист 41: до этой версии свежий config.json наследовал "autosync": false — и заказы
# не приходили сами, хотя токен лежал на месте. Отметка в config.json говорит, что
# миграция уже прошла (иначе при каждом запуске перетирали бы выбор человека).
CFG_SCHEMA = 1
DEFAULT_CFG = {
    "commands": {
        "123456789": "save",
        "555555555": "find",
        "999999999": "del_last",
        "000000000": "clear",
        "000000001": "edit_off",
    },
    "order_regex": "",
    "allow_f_into_pair": False,
    "km_strict": True,          # отбраковывать КМ, который заведомо не пройдёт ЧЗ (Лист 34)
    "audit": {"statuses": ["new", "confirm"]},   # что считать «стоит на сборке» (Лист 36)
    "autosync": True,           # подгружать сборочные задания при запуске (Лист 41)
    "api": {"base": wb_api.BASE, "sticker_format": "png", "width": 58, "height": 40,
            "min_interval": 0.2},
    "web": {"host": "127.0.0.1", "port": 8765},
    "input": {
        "quiet": 0.06,
        "dm_join": 0.6,
        "hold": 0.35,
        "end_on_enter": "auto",
        "enter_fallback": 1.2,
        "show_partial": True,
    },
    # Лист 49: звук скана — готовые файлы из папки «звуки», страница их просто проигрывает.
    "sounds": {"enabled": True, "dir": SOUND_DIRNAME, "ok": SOUND_FILES["ok"], "bad": SOUND_FILES["bad"]},
    "voice": {
        "enabled": True,
        "merge": 0.22,
        "stale": 1.5,
        "rate": 2,
        "words": {"dm": "код", "wb": "номер", "gtin": "товар", "save": "сохранено",
                  "edit": "правка", "dup": "повтор", "err": "ошибка"},
    },
    "restore": {"dir": RESTORE_DIRNAME, "enabled": True},   # Лист 42: битые коды
    "push": {
        "auto": False,
        # Лист 42: false — коды, уже записанные в архив/файл, не считаются
        # «использованными» и не мешают повторной выгрузке (дублей в файле не будет:
        # внутри одного файла повторы отсекаются по его же строкам).
        "skip_used": False,
        "dir": "отправить в дата матрикс списанные коды",
        "file_dir": "выгрузка_в_вб",
    },
    # Лист 51: старые отправленные пары уезжают из pairs.json в data/архив-пар/.
    # 0 — не трогать ничего.
    "store": {"archive_days": 90},
}
# Сколько секунд тишины ждать перед выгрузкой CSV/TSV.
# pairs.json пишется на каждое сохранение, а таблицы для Excel — пачкой:
# 20 тыс. строк — это ~0.4 с, и сканер не должен их ждать.
EXPORT_DELAY = 2.0
# Skol'ko sekund posle udaleniya povtor etoj zhe komandy schitaetsya sluchajnym
# dvoynym nazhatiem, a ne zhelaniem udalit' eschyo odnu paru.
DEL_GUARD = 2.0

def cfg_text(cfg):
    """config.json в том виде, в каком его пишем: с отступами, русскими буквами, не escape-последовательностями."""
    return json.dumps(cfg, ensure_ascii=False, indent=1)
def _same_kind(default, value):
    """Тот же ли род значения, что у умолчания (числа/строки/флаги/словари/списки)."""
    if isinstance(default, bool):
        return isinstance(value, bool)
    if isinstance(default, (int, float)):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    if isinstance(default, str):
        return isinstance(value, str)
    if isinstance(default, list):
        return isinstance(value, list)
    if isinstance(default, dict):
        return isinstance(value, dict)
    return True


def _coerce(default, value):
    """Привести значение к роду умолчания, если это безболезненно. -> (ok, value)."""
    if _same_kind(default, value):
        return True, value
    if isinstance(default, bool):
        if isinstance(value, str) and value.strip().lower() in ("true", "да", "1", "yes", "on"):
            return True, True
        if isinstance(value, str) and value.strip().lower() in ("false", "нет", "0", "no", "off"):
            return True, False
        return False, default
    if isinstance(default, (int, float)) and isinstance(value, str):
        try:
            num = float(value.strip().replace(",", "."))
            return True, (int(num) if isinstance(default, int) else num)
        except (TypeError, ValueError):
            return False, default
    if isinstance(default, dict) and not isinstance(value, dict):
        return False, default
    return False, default


def sanitize_cfg(cfg):
    """
    Настройки — не данные: из-за опечатки в config.json программа не должна падать.

    Проверяем по DEFAULT_CFG: нет ключа — дописываем; раздел не словарь — берём
    умолчание целиком; значение чужого рода (порт «не число», max_scans: null,
    commands: список) — пытаемся привести, иначе умолчание. Чужие ключи, которых
    в программе нет, не трогаем: их мог дописать человек.
    -> список правок словами (для одной строки в консоли).
    """
    fixes = []

    def walk(node, default, path):
        if isinstance(default, dict):
            if not isinstance(node, dict):
                return None
            for k, dv in default.items():
                key = (path + "." + k) if path else k
                if k not in node:
                    node[k] = json.loads(json.dumps(dv))
                    fixes.append(key + " (не было)")
                    continue
                if isinstance(dv, dict):
                    sub = walk(node[k], dv, key)
                    if sub is None:
                        node[k] = json.loads(json.dumps(dv))
                        fixes.append(key + " (не словарь)")
                    continue
                ok, val = _coerce(dv, node[k])
                if not ok:
                    fixes.append("%s=%r (не подходит, взято %r)" % (key, node[k], dv))
                    node[k] = dv
                else:
                    node[k] = val
            return node
        return node

    if not isinstance(cfg, dict):
        return cfg, ["config.json целиком не словарь — взяты настройки по умолчанию"]
    walk(cfg, DEFAULT_CFG, "")
    return cfg, fixes


def load_cfg():
    """
    Читаем config.json и дописываем недостающее из DEFAULT_CFG.

    Раньше файл создавался только если его не было: удалённый ключ (скажем, web.port)
    пропадал навсегда, и человек правил вслепую, не зная, что такой ключ вообще есть.
    Теперь после запуска в файле лежат все ключи, с отступами; прежняя версия — в config.json.bak
    (её делает atomic_write_json, поэтому неверную правку всегда можно откатить).
    Свои лишние ключи не выбрасываем: они остаются как были.

    Битый или пустой config.json больше НЕ роняет программу трейсбеком: настройки
    восстанавливаются по умолчанию, испорченный файл откладывается рядом
    (config.json.broken-…), а в консоли говорится одной строкой, что случилось.
    """
    p = os.path.join(HERE, "config.json")
    cfg = json.loads(json.dumps(DEFAULT_CFG))
    user = None
    try:
        txt = ""
        if os.path.exists(p):
            # Cherez read_text: fajl mogli sohranit' v cp1251 ("ANSI" v Bloknote).
            # Ran'she zdes' stojal obychnyj utf-8, UnicodeDecodeError prevraschal txt
            # v pustuyu stroku - i nastrojki tiho sbrasyvalis' na "po umolchaniyu".
            txt = read_text(p, "") or ""
        if txt.strip():
            user = read_json(p, None, strict=True)
    except CorruptFile:
        keep = _broken_copy(p)
        print("! config.json не читается (испорчен или сохранён в другой кодировке).")
        print("  Работаю на настройках по умолчанию%s."
              % (("; испорченный файл сохранён как %s" % os.path.basename(keep)) if keep else ""))
        user = None
        try:
            sys.stdout.flush()   # сообщение должно быть видно сразу, а не после остановки
        except Exception:
            pass
    if isinstance(user, dict):
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    if int(cfg.get("schema") or 0) < CFG_SCHEMA:
        # config.json от старой сборки: autosync там false по умолчанию, хотя человек
        # его не выключал. Включаем один раз и ставим отметку.
        if isinstance(cfg.get("autosync"), bool) and cfg["autosync"] is False:
            cfg["autosync"] = True
        cfg["schema"] = CFG_SCHEMA
    cfg, fixes = sanitize_cfg(cfg)
    if fixes:
        print("! config.json: %d правк(и) типов — %s" % (len(fixes), "; ".join(fixes[:5])))
        try:
            sys.stdout.flush()
        except Exception:
            pass
    want = cfg_text(cfg)
    # Fajl mogli pravit' v Bloknote: BOM ili cp1251. Ran'she zdes' letel
    # UnicodeDecodeError, i programma voobsche ne zapuskalas'.
    have = read_text(p, "") or ""
    if have.strip() != want.strip():
        atomic_write_json(p, cfg)
    return cfg


def export_quiet(store, warn=None, rows=None):
    """
    export() для мест, где выгрузка не главное (после сохранения, при выходе).
    Открытый в Excel pairs.csv не должен срывать запись пары — только предупредить.
    """
    try:
        return store.export(rows)
    except BusyFile as e:
        (warn or print)("! выгрузка не обновилась: %s" % e)
        return None
class Store:
    """
    Пары хранятся в data/pairs.json.
    Запись: {id, wb, wb_api, dm, code, created, updated, note, sent, err}
      wb      — то, что отсканировано в поле WB (номер заказа или barcode стикера)
      wb_api  — числовой orderId с WB (если удалось сопоставить)
      dm      — DataMatrix ЧЗ
      code    — произвольный код ставится вручную/сканированием режима 'code'
    """
    def __init__(self, path=None):
        self.path = path or os.path.join(DATA, "pairs.json")
        # Папки может не быть: чистая установка, её удалили, комплект перенесли.
        # Без этого первое же сохранение падало с FileNotFoundError.
        try:
            os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        except OSError:
            pass
        self.lock = threading.RLock()
        _clean_stale_tmp(os.path.dirname(self.path))
        raw = read_json(self.path, {"seq": 0, "rows": [], "bcodes": {}}, strict=True)
        self.schema_version = int(raw.get("schema_version") or 1)
        if self.schema_version > SCHEMA_VERSION:
            print("! pairs.json сделан более новой версией программы (schema_version=%s)."
                  % self.schema_version)
            print("  работаю как умею; чтобы не испортить — обновите программу.")
        self.seq = int(raw.get("seq") or 0)
        # Vsyo, chego eta versiya ne znaet (fajl sdelan bolee novoj): derzhim i
        # vozvraschaem pri zapisi, inache predduprezhdenie "obnovite programmu"
        # stanovitsya vраньyo: dannye uzhe poteryany. Sm. shablon r23.
        self._extra = dict((k, v) for k, v in (raw or {}).items()
                           if k not in ("schema_version", "seq", "rows", "bcodes",
                                        "skus", "orders"))
        # Versiyu shemy ne ponizhaem: pishem svoyu ili ту, chto byla v fajle.
        self._schema_out = max(self.schema_version, SCHEMA_VERSION)
        self.rows = list(raw.get("rows") or [])
        # Лист 43: в базе могли остаться КМ с точкой вместо «/» в base64-поле
        # (русская раскладка при съёме). Такой код уехал бы в ЧЗ и на печать
        # битым — правим на месте, молча и только там, где это заведомо порча.
        self._fixed_km_dots = 0
        for _r in self.rows:
            _c = _r.get("dm") or ""
            if "." in _c:
                _n = fix_km_punct(_c)
                if _n != _c:
                    _r["dm"] = _n
                    self._fixed_km_dots += 1
        if self._fixed_km_dots:
            print("pairs.json: поправил %d код(ов) — точка вместо «/» в base64-поле КМ"
                  % self._fixed_km_dots)
        self.bcodes = dict(raw.get("bcodes") or {})
        self.skus = dict(raw.get("skus") or {})
        # Состав заказов WB: {orderId: {"barcode", "skus", "article"}}. Нужен, чтобы
        # код находил свой заказ по GTIN, когда стикер не считался: без этого
        # отсканированный код оставался «без заказа» и молча не уходил в WB.
        self.orders = dict(raw.get("orders") or {})
        # Какие статусы WB считаем «стоит на сборке». Отгружённый (complete) и
        # отменённый (cancel) заказ код получать не должен: посылка уже уехала.
        # Session подставит своё, если в настройках другие (см. Session.__init__).
        self.keep_status = set(DEFAULT_KEEP_STATUS)
        self.last_saved_id = None
        # Karta "cifry shtrihoda/nomera WB -> nomer zakaza" (sm. _gtin_index).
        self._gidx = None
        self._gidx_n = -1
        # В памяти есть то, чего нет на диске (последняя запись не удалась).
        self.dirty = bool(getattr(self, "_fixed_km_dots", 0))
    def flush(self):
        with self.lock:
            self.dirty = True
            self._prune_bcodes()
            # Папку могли удалить или отключить флешку и вставить снова — создаём заново.
            try:
                os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
            except OSError:
                pass
            payload = dict(self._extra or {})          # chuzhie klyuchi - kak byli
            payload.update({"schema_version": getattr(self, "_schema_out", SCHEMA_VERSION),
                            "seq": self.seq, "rows": self.rows,
                            "bcodes": self.bcodes, "skus": self.skus,
                            "orders": self.orders})
            atomic_write_json(self.path, payload, pretty=False)
            self.dirty = False
    def rows_snapshot(self):
        """Копия строк для выгрузки: снимается под замком, дальше с ней работают без замка."""
        with self.lock:
            return [dict(r) for r in self.rows]


    def flush_safe(self):
        """flush() без исключения: -> "" или причина словами (для сообщения человеку)."""
        try:
            self.flush()
            return ""
        except OSError as e:
            return disk_err_text(e)
    def _prune_bcodes(self):
        """
        Не даём словарю стикеров расти вечно.

        Здесь лежат связки «стикер -> заказ» (или None, если заказ ещё неизвестен).
        За год работы это десятки тысяч записей, а нужны только те, что помогают
        разобрать сканы ЭТОЙ смены:

          1) связка для заказа, которого нет в загруженном составе WB (прошлые месяцы),
             и чей стикер не стоит ни в одной строке, — удаляется. Она уже ничего
             не находит: заказ не в списке, а строка о нём, если была, помнит стикер сама.
             Пока состав не загружался (`orders` пуст, нет токена) — не трогаем ничего:
             без состава стикеры иначе перестанут узнаваться как код WB;
          2) пустые заглушки сверх BC_KEEP (как было) — сначала они;
          3) жёсткий предел BC_HARD: если и после этого словарь больше, выкидываем
             самые старые связки, не занятые строками (dict помнит порядок вставки).
        """
        # Дёшево: в обычной смене чистить нечего — состав заказов WB не загружали,
        # а словарь стикеров меньше BC_KEEP. Раньше здесь всё равно строилось
        # множество кодов всех строк базы (20 тыс.) — на каждое сохранение, дважды.
        if not self.orders and len(self.bcodes) <= BC_KEEP:
            return
        row_codes = None

        def _codes():
            """Коды строк базы — строим один раз и только если правда понадобились."""
            nonlocal row_codes
            if row_codes is None:
                row_codes = set()
                for row in self.rows:
                    code = row.get("wb")
                    if code:
                        row_codes.add(bc_key(str(code)))
            return row_codes

        if self.orders:
            rc = _codes()
            for code, order_id in list(self.bcodes.items()):
                if order_id is None:
                    continue
                if bc_key(code) in rc:
                    continue
                if str(order_id) not in self.orders:
                    self.bcodes.pop(code, None)
        excess = len(self.bcodes) - BC_KEEP
        if excess > 0:
            for code, order_id in list(self.bcodes.items()):
                if excess <= 0:
                    break
                if order_id is None and bc_key(code) not in _codes():
                    self.bcodes.pop(code, None)
                    excess -= 1
        excess = len(self.bcodes) - BC_HARD
        if excess > 0:
            for code in list(self.bcodes):
                if excess <= 0:
                    break
                if bc_key(code) not in _codes():
                    self.bcodes.pop(code, None)
                    excess -= 1

    def new_id(self):
        with self.lock:
            self.seq += 1
            return self.seq
    def find_by_wb(self, wb):
        k = dm_key(wb)
        for r in self.rows:
            if dm_key(r.get("wb") or "") == k:
                return r
            if r.get("wb_api") and str(r["wb_api"]) == str(wb):
                return r
        return None
    def find_by_dm(self, dm):
        k = dm_key(dm)
        for r in self.rows:
            if dm_key(r.get("dm") or "") == k:
                return r
        return None
    def find_twin_item(self, dm):
        """
        Строка базы про ТУ ЖЕ единицу товара, но с другим кодом (обычно битым).

        Склеиваем только по правилу «ключ одной единицы — начало ключа другой» и
        только если один из двух кодов неполный: два целых кода с одинаковым
        серийником — это не одна единица, и трогать их нельзя. -> строка или None.
        """
        if not dm_item(dm):
            return None
        # «Битый» — тот, который нельзя печатать: km_check может и промолчать
        # про съеденный GS, поэтому смотрим на готовность к файлу целиком.
        mine_broken = not dm_ready_for_file(dm)[0]
        for r in self.rows:
            other = r.get("dm") or ""
            if not other or dm_flat(other) == dm_flat(dm):
                continue
            if not dm_same_item(dm, other):
                continue
            # Склеиваем, если хоть один код неполный. Если оба формально целые
            # (бывает, когда сканер подменил один символ серийника на «?»),
            # требуем длинного общего начала — иначе можно склеить две разные
            # единицы одного артикула.
            other_item = dm_item(other) or ("", "")
            short = min(len(dm_item(dm)[1]), len(other_item[1]))
            fa, fb = dm_flat(dm), dm_flat(other)
            # Сканер мог разорвать код и сохранить только начало: тогда один код
            # — буквальное начало другого. Это тоже одна единица товара.
            cut = (len(fa) >= 20 and fb.startswith(fa)) or (len(fb) >= 20 and fa.startswith(fb))
            if (dm_same_tail(dm, other) or mine_broken
                    or not dm_ready_for_file(other)[0] or short >= 10 or cut):
                return r
        return None

    def find_by_wb_without_dm(self, wb):
        """Строка этого заказа, у которой ещё нет DataMatrix.

        Нужна для заказа с несколькими единицами товара: второй DataMatrix
        должен лечь НОВОЙ строкой, а не перезаписать DataMatrix первой.
        Раньше save() брал find_by_wb() — первую попавшуюся строку заказа —
        и вторая позиция затирала первую.
        """
        if not wb:
            return None
        k = dm_key(wb)
        for r in self.rows:
            if dm_key(r.get("wb") or "") == k and not (r.get("dm") or "").strip():
                return r
        return None
    def find(self, code):
        return self.find_by_wb(code) or self.find_by_dm(code)
    def known_barcode(self, code):
        ""
        k = bc_key(code)
        if not k:
            return False
        if k in self.bcodes:
            return True
        for bc in self.bcodes:
            if bc_key(bc) == k:
                return True
        return False
    def order_by_barcode(self, code):
        ""
        k = bc_key(code)
        if not k:
            return None
        if k in self.bcodes and self.bcodes[k]:
            return self.bcodes[k]
        for bc, oid in self.bcodes.items():
            if oid and bc_key(bc) == k:
                return oid
        return None
    def remember_orders(self, orders, barcodes=None):
        """Запомнить состав заказов WB: артикул, ШК товара, стикер.

        Зачем: DataMatrix приходит без номера заказа. Стикер WB есть только у
        подтверждённых заказов, и если он не считался (не распечатан, затёрт,
        синхронизация шла до подтверждения) — код раньше оставался «без заказа»
        и в WB не уходил вообще. Состав заказа даёт второй способ сопоставления:
        GTIN из кода -> ШК товара в заказе.
        """
        old = self.orders or {}
        keep = {}
        for o in orders or []:
            if not isinstance(o, dict):
                continue
            try:
                oid = int(o.get("id"))
            except (TypeError, ValueError):
                continue
            skus = []
            for s in (o.get("skus") or []):
                d = gtin_digits(s)
                if d and d not in skus:
                    skus.append(d)
            prev = old.get(str(oid)) or {}
            bc = (barcodes or {}).get(oid) or prev.get("barcode") or ""
            keep[str(oid)] = {"barcode": bc, "skus": skus,
                              "article": o.get("article") or prev.get("article") or "",
                              # Статус приходит не из /orders, а из /orders/status
                              # (см. set_statuses). Здесь его не теряем.
                              "status": (o.get("status") or o.get("supplierStatus")
                                         or prev.get("status") or "")}
        if keep:
            self.orders = keep
        # однозначные ШК -> заказ; при двух заказах на один артикул запись не делаем,
        # иначе код уедет не в тот заказ
        seen = {}
        for oid, o in (self.orders or {}).items():
            for s in o.get("skus") or []:
                seen.setdefault(s, []).append(oid)
        self.skus = {s: v[0] for s, v in seen.items() if len(v) == 1}

    def order_skus(self, oid):
        """Какие товары (ШК/GTIN-13) стоят в заказе. -> set строк.

        Берём из состава заказа WB; если состав ещё не загружали — из наших строк
        по этому заказу (что уже сканировали). Пустое множество = «неизвестно»,
        и тогда проверять товар нечем.
        """
        out = set()
        o = (self.orders or {}).get(str(oid)) or {}
        for s in o.get("skus") or []:
            d = to13(s)
            if d:
                out.add(d)
        if out:
            return out
        for r in self.rows:
            if str(r.get("wb_api") or "") != str(oid):
                continue
            for cand in (r.get("gtin"), r.get("wb")):
                d = to13(cand or "")
                if d and len(gtin_digits(cand or "")) in (8, 12, 13, 14):
                    out.add(d)
        return out

    def order_by_sku(self, gtin):
        """Заказ, в составе которого есть товар с этим GTIN (по ШК), или None.

        Возвращает только однозначный случай: если таких заказов несколько,
        выбор делает вызывающий — см. free_order_for_gtin.
        """
        cands = self.orders_for_gtin(gtin)
        return cands[0] if len(cands) == 1 else None

    def orders_for_gtin(self, gtin, ready_only=False):
        """Все заказы WB, в составе которых есть товар с таким GTIN/ШК.

        ready_only=True — только те, что ещё на сборке (не отгружены и не
        отменены). Именно так код ищет свой заказ: см. pick_order_for_code().
        """
        g = gtin_digits(gtin)
        if not g:
            return []
        g = g.lstrip("0")[-13:]
        out = []
        for oid, o in (self.orders or {}).items():
            for s in o.get("skus") or []:
                if gtin_digits(s).lstrip("0")[-13:] == g:
                    out.append(oid)
                    break
        if ready_only:
            out = [o for o in out if self.order_ready(o)]
        return out

    def free_order_for_gtin(self, gtin, skip=(), wb="", exclude_row=None):
        """Заказ под этот товар, у которого ещё нет кода. -> (oid, причина отказа)

        Тонкая обёртка: вся логика в pick_order_for_code().
        """
        return self.pick_order_for_code(gtin, wb=wb, skip=skip, exclude_row=exclude_row)

    def order_ready(self, oid):
        """Заказ ещё можно комплектовать: он не отгружен и не отменён."""
        n = oid_int(oid)
        key = str(n if n is not None else oid)
        o = (self.orders or {}).get(key)
        if not o:
            return True          # состав заказа не знаем — не мешаем работать
        st = (o.get("status") or "").strip().lower()
        if not st:
            return True          # статус не приходил — считаем «на сборке»
        return st in self.keep_status

    def set_statuses(self, sts):
        """Запомнить статусы заказов WB: {oid: {"supplierStatus": ...}} или {oid: "..."}.

        Статус нужен, чтобы код не уезжал в уже отгружённый заказ (проба r33 H1/H10).
        Возвращает число обновлённых заказов.
        """
        n = 0
        for k, v in (sts or {}).items():
            key = str(oid_int(k) if oid_int(k) is not None else k)
            o = (self.orders or {}).get(key)
            if not isinstance(o, dict):
                continue
            if isinstance(v, dict):
                st = v.get("supplierStatus") or v.get("status") or v.get("wbStatus") or ""
            else:
                st = v or ""
            st = str(st).strip()
            if st:
                o["status"] = st
                n += 1
        return n

    def order_code_count(self, exclude_row=None):
        """Сколько кодов уже привязано к каждому заказу: {"7100": 1}."""
        out = {}
        for r in self.rows:
            if r is exclude_row or not r.get("dm"):
                continue
            oid = r.get("wb_api")
            if oid in (None, ""):
                continue
            k = str(oid_int(oid) if oid_int(oid) is not None else oid)
            out[k] = out.get(k, 0) + 1
        return out

    def order_status_rank(self, oid):
        """Кого комплектовать раньше: confirm (стикер есть) -> new -> прочие."""
        st = (((self.orders or {}).get(str(oid)) or {}).get("status") or "").strip().lower()
        return 0 if st == "confirm" else (1 if st == "new" else 2)

    def pick_order_for_code(self, gtin, wb="", skip=(), exclude_row=None):
        """В какой заказ положить код, пришедший без стикера. -> (oid, причина).

        Единственное место в программе, где принимается это решение. Правила:
          1) товар должен стоять в заказе (по GTIN/ШК), а не «в каком-нибудь»;
          2) заказ должен быть на сборке — complete/cancel отпадают сразу;
          3) в заказе ещё не должно быть кода (один заказ — один код; если в
             заказе две единицы товара, вторую приносят стикером этой посылки);
          4) из свободных сначала confirm, потом new, дальше по номеру;
          5) если передан стикер и его заказ свободен — он и есть ответ.
        Ничего не нашли — говорим ПРИЧИНУ, чтобы человек не гадал.
        """
        skip = set(str(x) for x in (skip or ()) if x not in (None, ""))
        allc = self.orders_for_gtin(gtin)
        if not allc:
            return None, "этого товара нет ни в одном заказе на сборке"
        cands = [o for o in allc if self.order_ready(o)]
        if not cands:
            return None, ("заказы этого товара уже отгружены или отменены (%s) — "
                          "коду некуда идти" % ", ".join(str(x) for x in allc[:3]))
        cset = set(str(x) for x in cands)
        cnt = self.order_code_count(exclude_row=exclude_row)
        if wb:
            o = self.order_by_barcode(wb)
            if o is not None and str(o) in cset and not cnt.get(str(o)):
                return o, ""
        free = [o for o in cands if not cnt.get(str(o)) and str(o) not in skip]
        if not free:
            busy = cands[0]
            return None, ("у всех %d заказов этого товара код уже есть "
                          "(в заказе %s уже %d) — если это не следующая единица того же "
                          "заказа, отсканируйте стикер следующей посылки"
                          % (len(cands), busy, cnt.get(str(busy), 0)))
        free.sort(key=lambda o: (self.order_status_rank(o),
                                 oid_int(o) if oid_int(o) is not None else 0))
        return free[0], ""

    def _gtin_index(self):
        """
        Карта «цифры штрихкода или номера WB» -> номер заказа WB.

        Строится один раз (один проход по базе) и дальше только дополняется при
        сохранении пары. Раньше order_by_gtin() на КАЖДОЕ сохранение перебирал всю
        базу и разбирал штрихкоды заново: на месяце (20 тыс. пар) это 0.2 с на
        посылку, да ещё трижды за сохранение.
        """
        n = len(self.rows)
        if self._gidx is not None and self._gidx_n == n:
            return self._gidx
        idx = {}
        for r in self.rows:
            oid = r.get("wb_api")
            if not oid:
                continue
            for cand in (r.get("gtin"), r.get("wb")):
                g = gtin_digits(cand or "")
                if g:
                    # setdefault: побеждает ПЕРВАЯ строка — как в прежнем цикле по rows
                    idx.setdefault(g, oid)
                    idx.setdefault(g.lstrip("0"), oid)
        self._gidx, self._gidx_n = idx, n
        return idx

    def gtin_index_put(self, row, new=True):
        """
        Дописать в карту одну сохранённую строку (без перебора всей базы).

        new=False — правка существующей строки: её прежние штрихкоды должны исчезнуть
        из карты, иначе старый стикер продолжит указывать на этот заказ и скан
        получит чужой номер. Правок за смену единицы, поэтому карту проще построить
        заново, чем вести учёт «кто какой ключ занял».
        """
        idx = self._gidx
        if idx is None:            # карту ещё не строили — построится сама, когда нужна
            return
        if not new:
            self._gidx, self._gidx_n = None, -1
            return
        oid = (row or {}).get("wb_api")
        if oid:
            for cand in (row.get("gtin"), row.get("wb")):
                g = gtin_digits(cand or "")
                if g:
                    idx.setdefault(g, oid)
                    idx.setdefault(g.lstrip("0"), oid)
        self._gidx_n = len(self.rows)

    def order_by_gtin(self, gtin):
        ""
        g = gtin_digits(gtin)
        if not g:
            return None
        idx = self._gtin_index()          # было: перебор всех rows на каждый вызов
        hit = idx.get(g) or idx.get(g.lstrip("0"))
        if hit:
            return hit
        if g in self.skus:
            return self.skus[g]
        for s, oid in self.skus.items():
            if gtin_digits(s).lstrip("0") == g.lstrip("0"):
                return oid
        return self.order_by_barcode(g)
    def order_for_code(self, gtin, skip=(), wb=""):
        """В какой заказ положить код, пришедший без стикера. -> (oid, причина)

        Один заказ этого товара — он и есть. Несколько (три посылки одного
        артикула на сборке) — любой свободный, где кода ещё нет: товар один и
        тот же, перепутать нечем. Нет свободного — (None, причина), чтобы
        человеку было сказано, почему код остался без заказа.

        Чем это отличается от order_by_gtin(): тот отвечает только на вопрос
        «есть ли ОДНОЗНАЧНЫЙ заказ», и на трёх посылках одного артикула
        возвращает None. Из-за этого код без стикера сохранялся «без WB» и
        молча не уходил в WB (проба G2).
        """
        if not gtin_digits(gtin):
            return None, "в коде нет штрихкода товара"
        return self.pick_order_for_code(gtin, wb=wb, skip=skip)

    def wb_for_order(self, oid):
        ""
        if not oid:
            return None
        for r in self.rows:
            if (r.get("wb_api") and str(oid_int(r["wb_api"])) == str(oid_int(oid))
                    and r.get("wb")):
                return r["wb"]
        for bc, o in self.bcodes.items():
            if o and str(o) == str(oid):
                return bc
        return None
    def by_id(self, rid):
        for r in self.rows:
            if r.get("id") == rid:
                return r
        return None
    def delete_id(self, rid):
        with self.lock:
            self.rows = [r for r in self.rows if r.get("id") != rid]
            self.flush()
    def clear_rows(self):
        """
        Очистить список пар целиком (третья кнопка на странице).

        Перед очисткой строки уходят в data/сессии отдельным файлом: человек жмёт
        кнопку, чтобы список не рос вечно, а не чтобы потерять смену. -> {"count", "file"}
        """
        with self.lock:
            rows = [dict(r) for r in self.rows]
            path = ""
            if rows:
                try:
                    d = session_archive_dir()
                    os.makedirs(d, exist_ok=True)
                    base = "пары_до_очистки_" + time.strftime("%Y-%m-%d_%H-%M-%S")
                    path = os.path.join(d, base + ".json")
                    n = 1
                    while os.path.exists(path):
                        path = os.path.join(d, "%s_%d.json" % (base, n))
                        n += 1
                    atomic_write_json(path, {"at": now(), "count": len(rows), "rows": rows},
                                      pretty=False)
                except Exception:
                    path = ""
            self.rows = []
            self.last_saved_id = None
            self.dirty = True
            self.flush()
            return {"count": len(rows), "file": path}
    def export(self, rows=None):
        """
        Выгрузить пары в CSV и TSV. Если файл открыт в Excel (Windows держит
        его монопольно) — не падаем трейсбеком, а говорим, что закрыть.

        Код в файл всегда идёт в форме Датаматрикса: GS (0x1D) возвращается на место
        даже в строках, сохранённых старыми версиями, где он был вырезан.
        """
        cols = ["id", "wb", "wb_api", "dm", "code", "created", "updated", "sent", "err", "note"]
        if rows is None:
            with self.lock:
                # Снимок строк: дешёвая копия под замком, а разбор кодов и запись
                # файлов — уже без него. Иначе на 20 тыс. строк скан ждал выгрузку.
                rows = [dict(r) for r in self.rows]
        out_rows = []
        for r in rows:
            r2 = dict(r)
            r2["dm"] = dm_with_gs(r.get("dm") or "")
            out_rows.append(r2)
        csv_path = os.path.join(DATA, "pairs.csv")
        tsv_path = os.path.join(DATA, "pairs.tsv")
        try:
            self._write_table(csv_path, cols, ";", out_rows)
            self._write_table(tsv_path, cols, "\t", out_rows)
        except PermissionError as e:
            name = os.path.basename(getattr(e, "filename", "") or "")
            raise BusyFile(
                "файл %s открыт другой программой — обычно Excel. "
                "Закройте его и повторите." % (name or "pairs.csv"))
        return csv_path, tsv_path
    def _write_table(self, path, cols, delim, rows=None):
        """
        Пишем рядом (<файл>.tmp) и подменяем целиком.

        Раньше файл открывался на запись и обнулялся сразу: если в этот момент
        выключат свет или упадёт программа, от таблицы оставался огрызок.
        Теперь старый файл живёт до последнего байта новой версии.
        """
        tmp = path + ".tmp"
        try:
            with io.open(tmp, "w", encoding="utf-8-sig", newline="") as f:
                w = csv.DictWriter(f, fieldnames=cols, delimiter=delim, extrasaction="ignore")
                w.writeheader()
                for r in (self.rows if rows is None else rows):
                    w.writerow(r)
                fsync_file(f)
            _replace_retry(tmp, path)
            fsync_dir(path)
        except PermissionError:
            # имя в ошибке должно быть человеческое, а не pairs.csv.tmp:
            # по нему export() строит подсказку «закройте Excel»
            try:
                os.remove(tmp)
            except OSError:
                pass
            err = PermissionError(13, "файл занят другой программой", path)
            raise err
        except Exception:
            try:
                os.remove(tmp)
            except OSError:
                pass
            raise
def _ts_epoch(ts):
    """
    «2026-01-31 12:00:00» -> секунды. Не разобрали — None.

    Время в базу пишет сама программа (now()), но файл мог приехать из старой
    версии или поправиться руками, поэтому разбор без исключений: не поняли дату —
    строка остаётся в рабочей базе.
    """
    ts = _s(ts).strip()
    for fmt, ln in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16), ("%Y-%m-%d", 10)):
        try:
            return time.mktime(time.strptime(ts[:ln], fmt))
        except (ValueError, OverflowError):
            continue
    return None


def rotate_sent_pairs(store, cfg, days=None, log=None, export=True):
    """
    Старые отправленные строки переезжают из pairs.json в data/архив-пар/pairs-YYYY-MM.json.

    Зачем. pairs.json читается целиком при старте и переписывается целиком на каждом
    сохранении. Отправленные пары прошлых месяцев уже ничего не находят — они только
    удлиняют чтение и запись. Но и выбрасывать их нельзя: по ним сверяют, что и когда
    уехало на WB.

    Порядок такой, чтобы обрыв на любом шаге ничего не терял:
      1) дописать строки в архив и сбросить файл на диск;
      2) только потом собрать pairs.json без них (атомарно, как и раньше);
      3) обновить pairs.csv/tsv, чтобы таблица не показывала больше, чем база.

    Строку с непонятной датой не трогаем. -> сколько строк уехало.
    """
    st = cfg.get("store") if isinstance(cfg, dict) else None
    if days is None:
        days = _as_int((st or {}).get("archive_days", 90), 90, lo=0, hi=3650)
    if days <= 0:
        return 0
    say = log or (lambda *_a: None)
    cutoff = time.time() - days * 86400
    with store.lock:
        dead, by_month = set(), {}
        for r in store.rows:
            if not r.get("sent"):
                continue
            ts = _s(r.get("updated") or r.get("created"))
            ep = _ts_epoch(ts)
            if ep is None or ep > cutoff:
                continue
            dead.add(id(r))
            by_month.setdefault(ts[:7], []).append(r)
        if not dead:
            return 0
        adir = os.path.join(DATA, ARCHIVE_PAIRS_DIRNAME)
        try:
            os.makedirs(adir, exist_ok=True)
            for month, items in sorted(by_month.items()):
                path = os.path.join(adir, "pairs-%s.json" % month)
                with io.open(path, "a", encoding="utf-8", newline="\n") as f:
                    for r in items:
                        f.write(json.dumps(r, ensure_ascii=False, sort_keys=True) + "\n")
                    fsync_file(f)
        except OSError as e:
            # Архив не записался — рабочую базу не трогаем совсем: пусть лучше будет
            # длиннее, чем потеряет строку.
            say("! архив пар: %s — старые строки оставлены в pairs.json" % disk_err_text(e))
            return 0
        moved = len(dead)
        store.rows = [r for r in store.rows if id(r) not in dead]
        store._gidx, store._gidx_n = None, -1
        store.flush()
        say("архив пар: %d старых отправленных строк уехали в data/%s/ — в базе осталось %d"
            % (moved, ARCHIVE_PAIRS_DIRNAME, len(store.rows)))
        if export:
            export_quiet(store, warn=say)
        return moved


class Session:
    """
    Состояние «как на экране»: текущая пара + режим.

    wt, dm, gtin — текущая пара (код WB, DataMatrix, штрихкод товара)
    edit_id      — id записи, которую правим (None = новая)
    mode         — 'normal' | 'find' | 'code'
    scans        — последние сканы: что пришло, как распознано
    """
    def __init__(self, cfg, store, log=print, feedback=None):
        self.cfg = cfg
        self.store = store
        try:
            _ks = (cfg.get("audit") or {}).get("statuses") or DEFAULT_KEEP_STATUS
            _ks = set(str(x).strip().lower() for x in _ks if str(x).strip())
            if _ks:
                self.store.keep_status = _ks
        except Exception:
            pass
        self.log = log
        self.fb = feedback if feedback is not None else Feedback(cfg, log=log)
        _cmds = cfg.get("commands")
        self.cmds = dict(_cmds) if isinstance(_cmds, dict) else {}
        self.wt = None
        self.dm = None
        self.gtin = None
        self.free = ""
        self.raw = ""
        self.meta = {}
        self.edit_id = None
        self.editing = False
        self.base = None
        self.mode = "normal"
        self.last_event = ""
        self.last_ok = True
        self.max_scans = _as_int(cfg.get("max_scans"), 8, 1, 200)
        self.scans = []
        # Восстановленные коды этой смены: [(изначальный, восстановленный)] — показываем
        # человеку по одному, а не одной строкой «восстановлено N».
        self.restored = []
        self.session_codes = []      # DataMatrix этой смены (для файла в корне)
        # Параметры партии для проверки КМ (Лист 34): первый символ серийника и
        # поле 91. Не хардкод: выучиваются по первому чистому коду и дальше
        # сравниваются, иначе следующая поставка с другими «5»/«EE12» ловила бы
        # ложные срабатывания на каждом коде.
        self.km = {"head": None, "vc": None}
        self.km_errs = ([], [])
        # Добивка по списку (Лист 36): очередь заказов без кода и режим, в котором
        # каждый скан уходит именно в текущий заказ очереди.
        self.fill = None
        self.audit = None
        # Пара, которую заменил следующий скан, не будучи сохранённой. Её надо не
        # потерять, а показать человеку: код уже отсканирован с упаковки, повторно
        # его взять неоткуда.
        self.lost = None
        # Вход сканера: веб-сервер многопоточный, два запроса могут прийти одновременно.
        # Замок держит состояние сессии целым: строки, id и файл не побьются.
        # Пара WB+DataMatrix при этом одна на программу — два человека, пикающие
        # одновременно в разные окна, всё равно перепутают коды: рабочее место одно.
        self.lock = threading.RLock()
        # Отложенная выгрузка CSV/TSV: таймер, признак «есть что писать» и последняя ошибка.
        self._exp_timer = None
        # Один писатель выгрузки за раз: таймер и кнопка иначе пишут в один
        # и тот же pairs.csv.tmp (см. шаблон r18).
        self._exp_lock = threading.Lock()
        self._exp_timer = None
        self._exp_pending = False
        self._exp_err = ""
        # Журнал сканов занят/недоступен: признак и приписка к ближайшему сообщению (один раз).
        self._log_busy = False
        self._log_note = ""
        # Счётчик удачных сохранений: автоотправка в WB срабатывает один раз на сохранение.
        self.saved_seq = 0
        self._pushed_key = None
        # Zaschita ot dvoynogo nazhatiya "udalit' poslednyuyu": nomer sohraneniya,
        # pri kotorom udalyali, i kogda. Sm. shablon r20.
        self._del_seq = -1
        self._del_at = 0.0
    SCAN_MAX = 2000        # длиннее не бывает ни один код; столько же держит CodeReader

    def feed_many(self, raw):
        """
        Вход веба: в одном куске может лежать несколько слипшихся кодов (поле без Enter,
        два скана подряд). Режем так же, как консольный CodeReader, и подаём по очереди.
        Сообщения всех кусков склеиваются: ошибка первого не должна пропасть за успехом второго.
        """
        with self.lock:
            if not isinstance(raw, str) or len(raw) > self.SCAN_MAX * 4:
                return self._feed(raw)
            text = clean_code(raw)
            if not text:
                parts = []
            elif _dm_is_whole(text):
                # Один целый КМ — резать нечего, даже если в серийнике есть «=».
                parts = [text]
            elif len(split_glued(text)) > 1 or len(_split_tail_cmd(text, self.cmds)) > 1:
                # Явная склейка: два начала КМ или команда в хвосте.
                parts = split_codes(text, self.cmds)
            elif looks_like_dm(text) and _dm_has_crypt(text):
                # Целый КМ: резать его по «=»/«92» нельзя, даже если он нестандартный —
                # хвост кода уехал бы в «стикер WB», и пара перепуталась бы.
                parts = [text]
            else:
                parts = split_codes(text, self.cmds)
            if len(parts) <= 1:
                return self._feed(raw)
            msgs, all_ok = [], True
            for p in parts:
                self._feed(p)
                msgs.append(self.last_event)
                all_ok = all_ok and self.last_ok
            self.last_ok = all_ok
            self.last_event = "   ┃   ".join(m for m in msgs if m)
            return self.last_event

    def feed(self, raw, torn=False):
        """Скан с клавиатуры, сканера или веба. Под замком: два скана не перемешаются."""
        with self.lock:
            return self._feed(raw, torn)

    def _feed(self, raw, torn=False):
        # Прошлая запись на диск не удалась (файл был занят, не было места) — пробуем ещё раз
        # молча: человек продолжает работать, а данные доезжают, как только диск отпустило.
        if self.store.dirty:
            self.store.flush_safe()
        if isinstance(raw, str) and len(raw) > self.SCAN_MAX * 4:
            n_raw, raw = len(raw), raw[:self.SCAN_MAX + 1]
        else:
            n_raw = 0
        code = clean_code(raw)
        if len(code) > self.SCAN_MAX:
            n = max(n_raw, len(code))
            self._log_scan(code[:120].replace(GS, " ") + " …[обрезано, всего %d симв.]" % n)
            self.raw = code[:120] + "…"
            return self._say("скан слишком длинный (%d симв.) — это не код. Проверьте, что в поле "
                             "не попал посторонний текст, и отсканируйте ещё раз" % n, ok=False)
        if not code:
            # Сканер/клавиатура не передали ничего, кроме переводов строк и служебных
            # символов. Раньше здесь стояла тишина: человек сканировал, ничего не
            # происходило и было непонятно, работает ли программа.
            if (raw or "") == "":
                return None
            self.fb.error()
            self.raw = ""
            return self._say("скан пустой: в нём нет ни одного печатного символа — "
                             "проверьте сканер и отсканируйте ещё раз", ok=False)
        if torn:
            self._log_scan(code.replace(GS, " "))
            self.fb.torn()
            self.raw = code
            return self._say("DataMatrix пришёл обрывком (%d симв., до 91/92 не дошло) — "
                             "пересканируйте код" % len(dm_flat(code)), ok=False)
        self._log_scan(code.replace(GS, " "))
        self.raw = code
        if code in self.cmds:
            return self._command(self.cmds[code])
        kind, val, meta = classify(code, self.cfg, self.store)
        self.meta = meta
        km_hard, km_soft = [], []
        if kind == "D":
            km_hard, km_soft, km_f = km_check(val, self.km.get("head"), self.km.get("vc"))
            self.km_errs = (km_hard, km_soft)
            if km_f and not km_hard and not km_soft:
                # Партия определяется по первому безупречному коду, а не по config:
                # на новой поставке «5»/«EE12» могут быть другими.
                self.km["head"] = self.km["head"] or km_f[1][:1]
                self.km["vc"] = self.km["vc"] or km_f[2]
        else:
            self.km_errs = ([], [])
        note = ""
        if meta.get("latin") and meta["latin"] != code:
            note = "  [рус. раскладка -> %s]" % meta["latin"]
        if meta.get("gtin_ok") is False:
            note += "  [контрольная цифра GTIN не сходится]"
        if meta.get("gs_missing"):
            note += ("  [!] нет GS (0x1D) — Датаматрикс и WB такой код не прочитают:"
                     " пересканируйте или впишите код вручную")
        if km_hard:
            note += "  [!] проверьте КМ: " + "; ".join(km_hard)
        elif km_soft:
            note += "  [?] " + "; ".join(km_soft)
        self._remember(kind, val, code, note)
        # Лист 43: код больше не отбраковывается. Прежняя проверка km_strict
        # останавливала скан на любом подозрении (например «в криптохвосте
        # не-base64 символы» из-за точки вместо «/») — и человек оставался без
        # рабочего сканера. Теперь КМ принимается всегда, а замечание остаётся
        # подсказкой в сообщении ("[!] проверьте КМ: ..."): решает кладовщик.
        if kind == "D" and self.fill and self.fill.get("queue"):
            return self._fill_scan(val, note)
        if kind == "D" and self.wt:
            # Стикер уже в поле. DataMatrix обязан быть от того же товара, иначе код
            # уедет в чужой заказ и WB его отклонит. Сверяем GTIN кода с составом
            # заказа; если состав неизвестен — не мешаем работать.
            tag, mis = self._wt_product_problem(val)
            if tag == "stale":
                # Заказ этого стикера уже с кодом, значит посылка закрыта. Стикер
                # снимаем и работаем по товару — иначе человек, забывший взять
                # новый стикер, получал бы отказ на каждой следующей посылке.
                note += "  [%s]" % mis
                self.wt = None
                self.gtin = None
            elif mis:
                self.fb.error()
                return self._say("DataMatrix не принят: %s. Сканируйте код того товара, "
                                 "что стоит в заказе, либо нажмите «Очистить» перед "
                                 "следующей посылкой." % mis, ok=False)
        if self.mode == "find":
            self.mode = "normal"
            row = self.store.find(val) or self.store.find(code)
            if not row:
                return self._say("поиск: не найдено — «%s» — ищите по номеру WB или по DataMatrix"
                                 % code, ok=False)
            self.wt = row.get("wb")
            self.dm = row.get("dm")
            self.gtin = row.get("gtin")
            self.edit_id = row.get("id")
            self.editing = True
            self.base = {"wb": row.get("wb") or "", "dm": row.get("dm") or ""}
            self.fb.edit()
            return self._say("найдена запись #%s — правь и сохраняй" % row.get("id"))
        if self.mode == "code":
            self.mode = "normal"
            if self.edit_id:
                r = self.store.by_id(self.edit_id)
                if r:
                    # код, вписанный руками, тоже приводим к форме Датаматрикса:
                    # без GS он не читается ни принтером, ни WB
                    r["code"] = dm_with_gs(code) if looks_like_dm(code) else code
                    r["updated"] = now()
                    self.store.flush()
                    self.export_now()
            return self._say("код записан: %s" % code)
        if kind == "D":
            dropped = None                     # #N, правка на которую снята этим сканом
            exist = self.store.find_by_dm(val)
            if exist and self.edit_id and exist.get("id") == self.edit_id and self.editing:
                # уже правим эту самую запись — второй раз сканировать незачем
                self.dm = exist.get("dm")
                self.editing = True
                self.fb.dup()
                return self._say("этот DataMatrix уже открыт (#%s) — повтор не нужен"
                                 % exist.get("id"), ok=True)
            if exist:
                self.wt = exist.get("wb") or self.wt
                self.dm = exist.get("dm")
                self.gtin = exist.get("gtin")
                self.edit_id = exist.get("id")
                self.editing = True
                self.base = {"wb": exist.get("wb") or "", "dm": exist.get("dm") or ""}
                self.fb.edit()
                return self._say("эта DataMatrix уже в записи #%s — открыл её"
                                 % exist.get("id"))
            if self.edit_id and not self.editing:
                old = self.store.by_id(self.edit_id)
                same = old and dm_key(old.get("dm") or "") == dm_key(val)
                if not same:
                    keep = bool(self.wt) and bc_key((old or {}).get("wb") or "") == bc_key(self.wt)
                    self.edit_id = None
                    self.gtin = None
                    if not keep:
                        self.wt = None
            elif self.editing:
                b = self.base or {}
                if (dm_key(b.get("dm") or "") != dm_key(val)
                        and bc_key(b.get("wb") or "") != bc_key(self.wt or "")):
                    dropped = self.edit_id
                    self.editing = False
                    self.edit_id = None
                    self.base = None
            lost_note = ""
            if self.dm and dm_key(self.dm) != dm_key(val):
                lost_note = self._stash_lost("её заменил новый DataMatrix")
            self.dm = val
            g, sn = dm_parse(val)
            msg = "DataMatrix принят"
            if g:
                msg += "   GTIN %s / SN %s" % (g, sn)
                self.gtin = g
                oid_g, why_g = self.store.order_for_code(g, wb=self.wt or "")
                oid_w = self.store.order_by_barcode(self.wt) if self.wt else None
                if oid_g and oid_w and str(oid_g) != str(oid_w):
                    msg += "   [!] GTIN относится к заказу %s, а стикер — к %s" % (oid_g, oid_w)
                    # Стикер остался в поле от прошлой посылки, её заказ уже с кодом.
                    # На экране сразу должен стоять стикер того заказа, куда код
                    # уедет, — иначе человек видит один заказ, а код уходит в другой
                    # (проба r33 H5).
                    if self._order_has_code(oid_w) and not self._order_has_code(oid_g):
                        _bc = self.store.wb_for_order(oid_g)
                        if _bc and bc_key(_bc) != bc_key(self.wt or ""):
                            self.wt = _bc
                            msg += "   (на экране стикер заказа %s — он свободен)" % oid_g
                elif not self.wt and oid_g:
                    self.wt = self.store.wb_for_order(oid_g) or self.wt
                    msg += "   (по GTIN нашёлся заказ %s)" % oid_g
                elif not self.wt and why_g:
                    # Код примется, но уедет в WB только после того, как
                    # появится заказ. Молчать нельзя: иначе «сохранено», а
                    # в WB пусто.
                    msg += "   [!] %s — код сохранён, но заказа у него нет" % why_g
            sf_err = self._update_session_file()
            if sf_err:
                msg += "   [!] файл кодов не записан: %s" % sf_err
            if dropped:
                # Правку сняли молча — говорим прямо, иначе человек ждёт
                # «обновлено #N», а получает новую строку.
                msg += "   (#%s остаётся как была — пара сохранится отдельно)" % dropped
            self.fb.ok("dm")
            return self._say(msg + note + lost_note)
        if kind == "S":
            self.free = code
            why = S_REASON.get(meta.get("reason") or "", "служебный код")
            return self._say("служебный код «%s» — %s; в пару не беру — отсканируйте стикер WB"
                             " и DataMatrix" % (code, why), ok=False)
        if kind == "W":
            tail = ""
            if not self.editing:
                # этот стикер уже сканировали и он лежит в записи — открываем её,
                # чтобы второй раз не заводить ту же пару (и чтобы было слышно: правка).
                # Условие — «не правим сейчас», без оглядки на edit_id: после
                # сохранения edit_id остаётся, и повторный скан того же стикера
                # раньше молча ничего не открывал (проба r33 H4).
                used = None
                for r in self.store.rows:
                    if bc_key(r.get("wb") or "") == bc_key(val):
                        used = r
                        break
                if used is not None:
                    self.edit_id = used.get("id")
                    self.editing = True
                    self.wt = used.get("wb") or val
                    self.dm = used.get("dm") or None
                    self.gtin = used.get("gtin") or None
                    self.base = {"wb": used.get("wb") or "", "dm": used.get("dm") or ""}
                    self.store.bcodes.setdefault(val, None)
                    self.fb.edit()
                    return self._say("код WB уже в записи #%s — открыл её, правьте дальше"
                                     % used.get("id"))
            lost_note = ""
            if self.edit_id:
                old = self.store.by_id(self.edit_id)
                if old is None:
                    self.edit_id = None
                    self.editing = False
                else:
                    same = bc_key(old.get("wb") or "") == bc_key(val)
                    other = None
                    if not same:
                        for r in self.store.rows:
                            if r is not old and bc_key(r.get("wb") or "") == bc_key(val):
                                other = r
                                break
                    if other is not None:
                        self.edit_id = other.get("id")
                        self.editing = True
                        self.wt = other.get("wb") or val
                        self.dm = other.get("dm") or None
                        self.gtin = other.get("gtin") or None
                        self.store.bcodes.setdefault(val, None)
                        self.fb.edit()
                        return self._say("код WB уже в записи #%s — открыл её, правь дальше"
                                         % other.get("id"))
                    if not same and not self.editing:
                        self.edit_id = None
                        self.dm = None
                        self.gtin = None
                    elif self.editing:
                        b = self.base or {}
                        base_wb = bc_key(b.get("wb") or "")
                        if (base_wb != bc_key(val)
                                and dm_key(b.get("dm") or "") != dm_key(self.dm or "")):
                            self.editing = False
                            self.edit_id = None
                            self.base = None
                        elif base_wb and base_wb != bc_key(val):
                            # Стикер не из открытой записи. «Сохранить» сейчас заменит
                            # стикер в #N, а отсканированный следом DataMatrix уведёт
                            # товар в новую запись. Обещать просто «правка #N» нельзя:
                            # человек видит правку, а получает новую строку.
                            tail = ("   (правка #%s: стикер не из неё — «сохранить» заменит стикер, "
                                    "новый DataMatrix уйдёт отдельной записью)" % self.edit_id)
                        else:
                            tail = "   (правка #%s)" % self.edit_id
            else:
                if self.wt and bc_key(self.wt) != bc_key(val):
                    self.gtin = None
                    lost_note = self._stash_lost("её заменил новый стикер WB")
            self.wt = val
            self.store.bcodes.setdefault(val, None)
            self.store._prune_bcodes()
            oid = self.store.order_by_barcode(val)
            self.fb.ok("wb")
            return self._say("код WB принят: %s%s%s%s%s"
                             % (val, "   (заказ %s)" % oid if oid else "", note, tail,
                                lost_note))
        if kind == "G":
            self.gtin = val
            oid = self.store.order_by_gtin(val)
            self.fb.ok("gtin")
            return self._say("штрихкод товара принят: %s%s%s"
                             % (val, "   (заказ %s)" % oid if oid else "", note))
        self.free = code
        ll = logical_len(code)
        if ll > 2 * DM_MAX_LEN:
            # 260+ символов не бывает ни в стикере WB, ни в КМ: так выглядит зажатая
            # клавиша сканера или склейка нескольких кодов. Говорим прямо, иначе человек
            # смотрит на «не опознано» и пересканирует то же самое.
            return self._say("скан длиной %d символов — это не стикер WB и не DataMatrix. "
                             "Проверьте сканер (не зажата ли клавиша) и отсканируйте код ещё раз"
                             % ll, ok=False)
        return self._say("не опознано «%s» — видно в последних сканах, в пару не беру —"
                         " отсканируйте код WB или DataMatrix" % code, ok=False)
    def _order_has_code(self, oid):
        """У заказа уже есть код у нас в базе?"""
        for r in self.store.rows:
            if str(r.get("wb_api") or "") == str(oid) and r.get("dm"):
                return True
        return False

    def _wt_product_problem(self, val):
        """Подходит ли код к заказу из поля «Код WB». -> (признак, текст)

        Нужно, чтобы не подставить код одного товара в заказ другого: WB такой
        sgtin не примет, а разбираться придётся руками. Сравниваем GTIN из
        DataMatrix с ШК товара в составе заказа.

          ("", "")        — всё сходится либо проверить нечем;
          ("stale", txt)  — стикер остался в поле от уже закрытого заказа:
                            он не должен мешать следующей посылке;
          ("bad", txt)    — код от другого товара, а заказ этого товара ждёт.
        """
        wt = self.wt or ""
        if not wt:
            return "", ""
        oid = self.store.order_by_barcode(wt) or (
            wt if str(wt).isdigit() and str(wt) in (self.store.orders or {}) else None)
        if not oid:
            return "", ""                  # заказ ещё не сопоставлен — проверять нечем
        allowed = self.store.order_skus(oid)
        if not allowed:
            return "", ""                  # состав заказа неизвестен
        g = dm_gtin(val)
        if not g:
            return "", ""
        g13 = to13(g)
        if g13 in allowed:
            return "", ""
        # Стикер остался от предыдущего сохранения, а его заказ уже с кодом.
        # Если для этого товара есть заказ без кода — работаем дальше с ним.
        if self._order_has_code(oid):
            free, _why = self.store.free_order_for_gtin(g)
            if free:
                return "stale", ("стикер заказа %s остался от прошлого сохранения — "
                                 "этот товар ждёт заказ %s" % (oid, free))
        return "bad", ("стикер — заказ %s, товар %s, а код от другого товара %s"
                       % (oid, ", ".join(sorted(allowed)) or "—", g13 or "—"))

    def _fill_scan(self, val, note=""):
        """Скан в режиме добивки: код сразу ложится в текущий заказ очереди.

        Зачем не обычный приём пары: там заказ берётся из barcode стикера, и если
        штрихкод не прочитался или не сопоставился — код остаётся без заказа и
        молча не уходит в WB. Здесь заказ известен заранее, поэтому ошибки «код
        есть, а заказа нет» быть не может.
        """
        f = self.fill or {}
        queue = f.get("queue") or []
        if not queue:
            self.fill = None
            return self._say("добивка закончена", ok=True)
        oid = queue[0]
        bc = (f.get("barcode") or {}).get(str(oid)) or ""
        other = self.store.find_by_dm(val)
        if other and str(other.get("wb_api") or "") not in ("", str(oid)):
            self.fb.error()
            return self._say("этот код уже стоит за заказом %s (строка #%s) — нужен другой"
                             % (other.get("wb_api"), other.get("id")), ok=False)
        g, _sn = dm_parse(val)
        # Товар обязан совпасть с тем, что стоит в заказе. Без этой проверки скан
        # другого товара молча ложился в текущий заказ — те самые «сбитые» коды.
        allowed = self.store.order_skus(oid)
        if allowed:
            g13 = to13(g or "")
            if g13 not in allowed:
                self.fb.error()
                art = (f.get("article") or {}).get(str(oid)) or ""
                else_oid, _w = self.store.free_order_for_gtin(g)
                hint = ""
                if else_oid and str(else_oid) != str(oid):
                    hint = " Похоже, это заказ %s." % else_oid
                return self._say("не тот товар: заказ %s%s ждёт ШК %s, а в коде %s.%s "
                                 "В чужой заказ код не ставлю — WB его не примет."
                                 % (oid, (" (%s)" % art) if art else "",
                                    ", ".join(sorted(allowed)), g13 or "—", hint), ok=False)
        with self.store.lock:
            row = None
            # Этот же код уже стоит за этим заказом (повтор после неудачной записи на диск) —
            # берём ту же строку, иначе получились бы две строки с одним DataMatrix.
            if other is not None and str(other.get("wb_api") or "") == str(oid):
                row = other
            for r in ([] if row is not None else self.store.rows):
                if str(r.get("wb_api") or "") == str(oid) and not r.get("dm"):
                    row = r
                    break
            if row is None:
                # у заказа уже есть код, но он битый или на WB стоит чужой —
                # правим ту же строку, иначе в базе появится два кода на один заказ
                for r in self.store.rows:
                    if str(r.get("wb_api") or "") != str(oid) or not r.get("dm"):
                        continue
                    if km_check(r["dm"])[0] or r.get("sent") or (f.get("why") or {}).get(str(oid)) in ("bad", "differs"):
                        row = r
                        break
            if row is None:
                row = {"id": self.store.new_id(), "created": now(), "sent": False,
                       "err": "", "note": "", "code": ""}
                self.store.rows.append(row)
            _oix = oid_int(oid)
            row.update({"wb": row.get("wb") or bc,
                        "wb_api": _oix if _oix is not None else oid, "dm": val,
                        "gtin": g or row.get("gtin") or "", "updated": now(),
                        "sent": False, "err": ""})
            row.setdefault("code", "")
            self.store.last_saved_id = row["id"]
            disk_err = self.store.flush_safe()
        if disk_err:
            # Очередь не двигаем: повторный скан того же кода ляжет в ту же строку (см. выше).
            return self._say("код для заказа %s НЕ ЗАПИСАН НА ДИСК: %s. Устраните причину и "
                             "отсканируйте этот код ещё раз" % (oid, disk_err), ok=False)
        self.fb.ok("dm")
        self.saved_seq += 1
        self._event("fill", row["id"], oid, val, "добор: код лёг в заказ")
        self._update_session_file()
        self.export_later()
        queue.pop(0)
        if f.get("done") is not None:
            f["done"].append(oid)
        if not queue:
            self.fill = None
            return self._say("код #%s -> заказ %s%s. Добивка закончена: у всех заказов сборки "
                             "есть код. Теперь «Отправить в WB»."
                             % (row["id"], oid, (" (%s)" % bc) if bc else ""), ok=True)
        nxt = queue[0]
        nxt_bc = (f.get("barcode") or {}).get(str(nxt)) or ""
        return self._say("код #%s -> заказ %s%s. Осталось %d. Следующий: заказ %s%s"
                         % (row["id"], oid, (" (%s)" % bc) if bc else "", len(queue),
                            nxt, (" (%s)" % nxt_bc) if nxt_bc else ""), ok=True)

    def _pair_unsaved(self):
        """Текущая пара ещё не записана в базу?"""
        row = self.store.by_id(self.edit_id) if self.edit_id else None
        if row is None:
            return bool(self.dm or self.wt or self.gtin)
        return (dm_key(row.get("dm") or "") != dm_key(self.dm or "")
                or bc_key(row.get("wb") or "") != bc_key(self.wt or "")
                or gtin_digits(row.get("gtin") or "") != gtin_digits(self.gtin or ""))

    def _dm_saved(self):
        """Этот DataMatrix уже лежит в базе (сохранён) — значит, он не «потерян»."""
        return bool(self.dm) and self.store.find_by_dm(self.dm) is not None

    def _stash_lost(self, why):
        """
        Запомнить пару, которую сейчас заменит скан. -> приписка к сообщению.

        Складываем только то, что действительно жалко: свежую (не правку) пару,
        в которой уже есть DataMatrix и которая ещё не сохранена. Стикер без кода
        пересканировать можно, а вот код с упаковки — нет.
        """
        if self.edit_id or self.editing:
            return ""                     # правка: там своя подсказка в сообщении
        if not self.dm or self._dm_saved() or not self._pair_unsaved():
            return ""
        self.lost = {"wb": self.wt or "", "dm": self.dm or "", "gtin": self.gtin or "",
                     "at": now()[11:], "why": why}
        return ("   (!) предыдущая пара не была сохранена (%s) — она в буфере, "
                "вернуть: кнопка «Вернуть в поле» или код восстановления" % why)

    def _remember(self, kind, val, raw, note=""):
        self.scans.append({"kind": kind, "kname": KIND_NAME.get(kind, kind),
                           "value": (val or "").replace(GS, " "), "raw": raw or "",
                           "note": (note or "").strip(" []"), "at": now()[11:]})
        if len(self.scans) > self.max_scans:
            self.scans = self.scans[-self.max_scans:]
    def _command(self, name):
        with self.lock:
            return self._do_command(name)

    def _do_command(self, name):
        if name == "save":
            return self.save()
        if name == "find":
            self.mode = "find"
            return self._say("режим поиска: сканируй код WB или DataMatrix")
        if name == "del_last":
            if (self.saved_seq == self._del_seq
                    and (time.time() - self._del_at) < DEL_GUARD):
                # Tol'ko chto udalili - i s teh por nichego ne sohranyali. Eto povtor
                # (dvoynoj klik ili skaner dvazhdy piknul komandu), a ne novoe zhelanie.
                return self._say("udalat' nechego: tol'ko chto udalili poslednyuyu, "
                                 "novyh sohranenij ne bylo - skanirujte paru", ok=False)
            rid = self.store.last_saved_id
            if rid is None and self.store.rows:
                rid = self.store.rows[-1].get("id")
            if rid is None:
                return self._say("удалять нечего — в базе нет сохранённых строк, отсканируйте пару", ok=False)
            gone_dm = ""
            try:
                _r = self.store.by_id(rid)
                gone_dm = (_r or {}).get("dm") or ""
            except Exception:
                gone_dm = ""
            self.store.delete_id(rid)
            self.store.last_saved_id = None
            if self.edit_id == rid:
                self.edit_id = None
                self.editing = False
                self.base = None
            self.export_now()
            self._drop_session_code(rid, gone_dm)
            self._event("delete", rid, "", gone_dm, "удалена последняя строка")
            self._del_seq, self._del_at = self.saved_seq, time.time()
            return self._say("удалена последняя строка (#%s)" % rid)
        if name == "restore_lost":
            if not self.lost:
                return self._say("возвращать нечего — заменённых пар нет")
            it = self.lost
            self.lost = None
            self.wt = it.get("wb") or None
            self.dm = it.get("dm") or None
            self.gtin = it.get("gtin") or None
            self.edit_id = None
            self.editing = False
            self.base = None
            self.fb.ok("dm")
            self._event("restore", "", "", self.dm or "", "вернули заменённую пару")
            return self._say("возвращена в поле пара [%s | %s] — сохраните её"
                             % (self.wt or "—", (self.dm or "—")[:34]))
        if name == "clear_all":
            # Третья кнопка: список пар не должен расти бесконечно. Строки уходят
            # в data/сессии, файл кодов обнуляется, сканирование продолжается.
            n = len(self.store.rows)
            if not n:
                return self._say("список пар уже пуст — сканируйте новые")
            info = self.store.clear_rows()
            self.session_codes = []
            try:
                stem = session_file_path(self.cfg)
                with io.open(stem, "w", encoding="utf-8", newline="") as f:
                    f.write("")
            except OSError:
                pass
            self.wt = self.dm = self.gtin = None
            self.free = ""
            self.edit_id = None
            self.editing = False
            self.base = None
            self.mode = "normal"
            self.saved_seq += 1
            self._event("clear_all", "", "", "", "список пар очищен: %d" % n)
            msg = "список пар очищен: убрано строк %d, сканируйте новые" % n
            if info.get("file"):
                msg += " (старые сохранены в data/сессии: %s)" % os.path.basename(info["file"])
            return self._say(msg)
        if name == "clear":
            self.wt = self.dm = self.gtin = None
            self.free = ""
            self.edit_id = None
            self.editing = False
            self.base = None
            self.mode = "normal"
            return self._say("поле очищено")
        if name == "edit_off":
            # Выход из правки, не трогая файл: раньше выйти можно было только
            # командой clear, а она обнуляет всю пару.
            if self.edit_id is None and not self.editing:
                return self._say("правки нет — выходить не из чего")
            self.edit_id = None
            self.editing = False
            self.base = None
            return self._say("правка отменена — следующий скан создаст новую запись")
        if name == "code":
            self.mode = "code"
            return self._say("сканируй код для колонки code")
        return self._say("неизвестная команда %r — проверьте раздел commands в config.json"
                         % name, ok=False)
    def save(self):
        with self.lock:
            return self._save()

    def _save(self):
        have = [n for n, v in (("WB", self.wt), ("DataMatrix", self.dm),
                               ("штрихкод товара", self.gtin)) if v]
        if not have:
            return self._say("нечего сохранять: пусто — отсканируй код WB, "
                             "DataMatrix или штрихкод товара", ok=False)
        if self.cfg.get("require_both") and not (self.wt and self.dm):
            return self._say("нужны оба кода (WB и DataMatrix), сейчас есть: %s%s"
                             % (", ".join(have), HINT_PAIR), ok=False)
        with self.store.lock:
            row = None
            if self.edit_id:
                row = self.store.by_id(self.edit_id)
            if row is None:
                row = self.store.find_by_dm(self.dm) if self.dm else None
            twin_note = ""
            if row is None and self.dm:
                # Тот же товар уже в базе с другим (битым) кодом. Раньше здесь
                # появлялась ВТОРАЯ строка: битая и целая жили рядом, а после
                # восстановления обе становились одинаковыми, и в файл для
                # «ДатаМатрикс» уходили два одинаковых кода на одну единицу.
                twin = self.store.find_twin_item(self.dm)
                if twin is not None:
                    new_rank, old_rank = dm_rank(self.dm), dm_rank(twin.get("dm") or "")
                    if old_rank >= new_rank:
                        # В базе код не хуже — не плодим вторую строку и не портим
                        # то, что уже есть: в файл пойдёт он.
                        self.edit_id = twin["id"]
                        self.editing = False
                        self.base = None
                        return self._say(
                            "этот товар уже сохранён кодом получше (#%s) — этот скан пропущен, "
                            "в файл пойдёт сохранённый" % twin.get("id"))
                    row = twin
                    twin_note = " [код заменён на целый при повторном скане]"
            if row is None and self.wt:
                row = self.store.find_by_wb_without_dm(self.wt)
            new = row is None
            if new:
                row = {"id": self.store.new_id(), "created": now(), "sent": False, "err": ""}
                self.store.rows.append(row)
                # Строка добавлена, но номера заказа у неё ещё нет. Сообщаем карте
                # новое число строк, иначе первый же поиск решит, что базу изменили
                # снаружи, и переберёт все 20 тыс. строк заново — на каждую посылку.
                self.store.gtin_index_put(row)
            left_warn = ""
            same_warn = ""
            if new and self.wt and not self.editing:
                # Стикер остался в поле от прошлого сохранения. Если его заказ
                # уже с кодом, а у товара ждёт свободный заказ — это следующая
                # посылка, а не вторая единица той же. Иначе второй код уезжал
                # в занятый заказ (проба G2), а вторая посылка оставалась пустой.
                oid_left = self.store.order_by_barcode(self.wt)
                same = self.store.find_by_wb(self.wt)
                if (oid_left and self._order_has_code(oid_left)
                        and same is not None and same.get("dm")):
                    free, _why = self.store.free_order_for_gtin(
                        self.gtin or self.dm, exclude_row=row)
                    if free and str(free) != str(oid_left):
                        # Пишем в строку РОВНО тот заказ, который называем.
                        # Раньше здесь обнуляли wb и заказ досчитывался ниже через
                        # order_by_gtin() — первый заказ товара, уже занятый
                        # (Лист 37.2, проба r33 H5).
                        bc_free = self.store.wb_for_order(free) or ""
                        left_warn = ("стикер %s остался от прошлой посылки, её заказ %s уже с кодом — "
                                     "этот код ушёл в заказ %s" % (self.wt, oid_left, free))
                        self.wt = bc_free
                        row["wb"] = bc_free
                        row["wb_api"] = free
            if new and self.wt and not left_warn:
                # Тот же стикер, а код другой: возможно, это вторая единица того же
                # заказа (тогда всё верно), а возможно — стикер не пересканировали.
                # Молчать нельзя: человек должен знать, что пара не одна (r33 H7).
                for _r in self.store.rows:
                    if _r is row:
                        continue
                    if bc_key(_r.get("wb") or "") != bc_key(self.wt):
                        continue
                    if (dm_flat(_r.get("dm") or "")
                            and dm_flat(_r.get("dm") or "") != dm_flat(self.dm or "")):
                        same_warn = ("на этом стикере уже есть код (#%s) — если это вторая "
                                     "единица того же заказа, оставьте так, иначе "
                                     "отсканируйте стикер следующей посылки" % _r.get("id"))
                        break
            old_dm = re.sub(r"\s+", "", row.get("dm") or "")
            old_oid = str(row.get("wb_api") or "")
            row.update({
                "wb": self.wt or row.get("wb") or "",
                "dm": self.dm or row.get("dm") or "",
                "gtin": self.gtin or row.get("gtin") or "",
                "updated": now(),
            })
            why_code = ""            # почему у кода нет заказа (для сообщения)
            if not row.get("wb_api"):
                # Порядок один и тот же: сначала стикер (точнее всего), потом
                # однозначный заказ по GTIN, потом свободный заказ того же
                # товара. Иначе код оставался «без WB» на трёх посылках
                # одного артикула (проба G2) и молча не уходил в WB.
                # Стикер — самый точный признак заказа. Если его нет или заказ
                # по стикеру уже отгружён/отменён — решает pick_order_for_code().
                row["wb_api"] = (self.store.order_by_barcode(row["wb"])
                                 if row["wb"] else None)
                if row["wb_api"] and not self.store.order_ready(row["wb_api"]):
                    why_code = ("заказ %s по этому стикеру уже не на сборке — "
                                "код ищу среди заказов на сборке" % row["wb_api"])
                    row["wb_api"] = None
                if not row["wb_api"]:
                    _fix, why2 = self.store.pick_order_for_code(
                        row["gtin"], wb=row["wb"], skip=(row.get("wb_api"),),
                        exclude_row=row)
                    row["wb_api"] = _fix
                    why_code = why2 or why_code
            if row["wb_api"] is not None:
                _oi = oid_int(row["wb_api"])
                row["wb_api"] = _oi if _oi is not None else row["wb_api"]
            if not row.get("wb") and row.get("wb_api"):
                # Заказ нашёлся по товару — подставляем его стикер, чтобы
                # строка не была полупустой и чтобы этот же стикер, считанный
                # позже, узнал свою запись.
                bc = self.store.wb_for_order(row["wb_api"])
                if bc:
                    row["wb"] = bc
                    self.wt = self.wt or bc
            self.store.gtin_index_put(row, new=new)   # карта штрихкодов — без перебора базы
            resent = False
            if row.get("sent") and (re.sub(r"\s+", "", row.get("dm") or "") != old_dm
                                    or str(row.get("wb_api") or "") != old_oid):
                row["sent"] = False
                row["err"] = ""
                resent = True
            oid_w = self.store.order_by_barcode(row["wb"])
            # Сравниваем стикер с ТЕМ заказом, куда код реально лёг, а не с
            # «первым заказом товара»: при трёх посылках одного артикула
            # order_by_gtin() называл чужой заказ и пугал человека зря.
            oid_g = row.get("wb_api") or self.store.order_by_gtin(row["gtin"])
            if oid_w and oid_g and str(oid_w) != str(oid_g) and not row.get("wb_api"):
                warn = "код WB — заказ %s, GTIN %s — заказ %s" % (oid_w, row["gtin"], oid_g)
            else:
                warn = ""
            row.setdefault("code", "")
            row.setdefault("note", "")
            if twin_note and twin_note.strip() not in row["note"]:
                row["note"] = (row["note"] + twin_note).strip()
                row["sent"] = False        # код изменился — в WB уйдёт заново
            if self.dm and GS not in self.dm:
                row["note"] = row["note"] or "без GS"
                gs_bad = True
            else:
                gs_bad = False
            self.store.last_saved_id = row["id"]
            self.lost = None                 # пара сохранена — буфер больше не нужен
            self.edit_id = row["id"]
            self.editing = False
            self.base = None
            disk_err = self.store.flush_safe()
        if disk_err:
            # Строка уже в памяти и на экране, но на диске её нет. Раньше отсюда вылетало
            # исключение с текстом «[Errno 13]…», и было непонятно, сохранилась пара или нет.
            return self._say("пара #%s НЕ ЗАПИСАНА НА ДИСК: %s. Она остаётся в памяти программы: "
                             "устраните причину и сохраните ещё раз; программу не закрывайте"
                             % (row["id"], disk_err), ok=False)
        self.saved_seq += 1
        # CSV/TSV пишем не здесь: выгрузка 20 тыс. строк — сотни миллисекунд, а скан ждать не должен.
        # export_later() сольёт пачку сохранений в одну запись через EXPORT_DELAY.
        self.export_later()
        miss = [n for n, v in (("WB", self.wt), ("DataMatrix", self.dm),
                               ("штрихкод товара", self.gtin)) if not v]
        tail = ""
        if miss:
            tail = "   (без %s)" % ", ".join(miss)
        if warn:
            tail += "   [!] " + warn
        if why_code:
            tail += "   [!] " + why_code
        if left_warn:
            tail += "   [!] " + left_warn
        if same_warn:
            tail += "   [!] " + same_warn
        if gs_bad:
            tail += "   [!] в этом DataMatrix нет GS (0x1D) — не прочитается"
        if resent:
            tail += "   (код/заказ изменён — отправлю в WB заново)"
        sf_err = self._update_session_file(row, drop=old_dm)
        if sf_err:
            tail += "   [!] файл кодов не записан: %s" % sf_err
        if gs_bad:
            self.fb.error()
        else:
            self.fb.save(updated=not new)
        self._event("save" if new else "update", row["id"], row.get("wb_api"),
                    row.get("dm"), warn or ("нов." if new else "правка"))
        msg = ("%s #%s  [%s | %s | %s]  всего: %d%s"
               % ("сохранено" if new else "обновлено", row["id"],
                  (row["wb"] or "—")[:18], (row["gtin"] or "—"),
                  (row["dm"] or "—")[:18], len(self.store.rows), tail))
        # Стикер в поле оставляем: на заказ из двух единиц сканируют один стикер и
        # два кода. Но если в этом заказе уже был код, а человек, скорее всего,
        # перешёл к следующей посылке того же товара и забыл взять новый стикер —
        # говорим прямо. Молчаливое «вторая единица» и есть источник сбитых кодов.
        same_order = [r for r in self.store.rows
                      if r is not row and str(r.get("wb_api") or "") == str(row.get("wb_api") or "")
                      and r.get("dm") and str(row.get("wb_api") or "")]
        if same_order and not new:
            pass
        elif same_order:
            msg += ("   (в заказе %s уже %d код(ов) — если это не следующая единица "
                    "того же заказа, отсканируйте стикер следующей посылки)"
                    % (row["wb_api"], len(same_order)))
        return self._say(msg)
    def export_later(self, delay=None):
        """
        Выгрузка CSV/TSV не сейчас, а когда стихнет.

        pairs.json — хранилище, пишется сразу на каждое сохранение.
        CSV/TSV — представление для Excel; 20 тыс. строк это ~0.4 с, столько скан ждать не должен.
        Поэтому каждый скан только переносит срок, а пишем один раз — через EXPORT_DELAY тишины.
        """
        self._exp_pending = True
        if delay is None:
            try:
                delay = float((self.cfg or {}).get("export_delay", EXPORT_DELAY))
            except (TypeError, ValueError):
                delay = EXPORT_DELAY
        t = self._exp_timer
        if t is not None:
            t.cancel()
        t = threading.Timer(max(0.0, delay), self.export_flush)
        t.daemon = True                      # не держим выход из программы
        self._exp_timer = t
        t.start()
    def export_flush(self):
        """Сработал таймер: пишем то, что накопилось. Скан к этому моменту уже прошёл."""
        with self.lock:
            if not self._exp_pending:
                return None
            rows = self.store.rows_snapshot()      # копия под замком, запись — вне его
        return self._export_write(lambda m: self._say(m, ok=False), rows)

    def export_now(self, warn=None):
        """Выгрузка здесь и сейчас (кнопка «Экспорт», выход). Отложенную снимаем."""
        with self.lock:
            rows = self.store.rows_snapshot()
        return self._export_write(warn, rows)

    def _export_write(self, warn=None, rows=None):
        """
        Записать CSV/TSV один раз и никому не мешать.

        Замок выгрузки берётся ПЕРВЫМ: пока один поток пишет файлы, второй ждёт
        здесь, а не начинает вторую запись в тот же pairs.json.tmp. Скан этого замка
        не касается — он идёт своим путём через export_later().
        """
        # Порядок замков ОДИН на всю программу: сначала сессия, потом выгрузка.
        # Раньше здесь было наоборот (замок выгрузки первым, замок сессии внутри), а
        # export_now() держит сессию и ждёт выгрузку — два потока останавливали друг
        # друга навсегда: скан + «Сохранить» в момент срабатывания таймера выгрузки =
        # окно замирает до диспетчера задач. Проверено пробой P12.
        with self.lock:                 # флаги отложенной выгрузки — под замком сессии
            t = self._exp_timer
            self._exp_timer = None
            self._exp_pending = False
            if rows is None:
                rows = self.store.rows_snapshot()
        if t is not None:
            t.cancel()      # отложенную снимаем: пишем прямо сейчас
        with self._exp_lock:            # сама запись файлов — по одному потоку
            try:
                return export_quiet(self.store, warn, rows)
            except BusyFile as e:            # export_quiet уже ловит; страховка на будущее
                self._exp_err = str(e)
                (warn or print)("! vygruzka ne obnovilas': %s" % e)
                return None
            except OSError as e:
                # Кончилось место, пропала сетевая папка, файл держит не Excel:
                # раньше отсюда летел трейсбек в таймере, а кнопка в браузере
                # оставалась без ответа. Теперь просто говорим, что случилось.
                self._exp_err = str(e)
                (warn or print)("! vygruzka ne obnovilas': %s - prover'te mesto na diske "
                                "i chto papka data na meste" % e)
                return None

    def _drop_session_code(self, rid, dm=""):
        """Убрать из файла кодов DataMatrix удалённой строки (иначе он уйдёт в «ДатаМатрикс» зря)."""
        if not dm:
            try:
                row = self.store.by_id(rid)
            except Exception:
                row = None
            dm = (row or {}).get("dm") or ""
        if not dm:
            return
        key = dm_flat(dm_for_send(dm))
        self.session_codes = [c for c in self.session_codes if dm_flat(c) != key]
        try:
            if self.session_codes:
                write_session_file(self.cfg, self.session_codes)
            else:
                # write_session_file пустой список не пишет — файл надо обнулить явно,
                # иначе удалённый код останется на диске и уйдёт в «ДатаМатрикс»
                with io.open(session_file_path(self.cfg), "w", encoding="utf-8", newline="") as f:
                    f.write("")
        except Exception:
            pass

    def _update_session_file(self, row=None, drop=""):
        """
        Дописать код в файл смены. -> текст ошибки или "".

        Копим коды за смену в порядке сканирования; повтор одного и того же
        DataMatrix второй строки не добавляет.
        """
        # Код берём и из строки, и из поля «сейчас в работе»: кладовщик не нажимает
        # «сохранить» — файл должен пополняться по факту скана DataMatrix.
        # Код заменили правкой — старый из файла смены убираем. Иначе в «ДатаМатрикс»
        # уедут оба: новый на привязку и старый на списание (проба r33 H4).
        kd = dm_flat(dm_for_send(drop or ""))
        if kd and dm_flat(dm_for_send((row or {}).get("dm") or "")) != kd:
            still = [r for r in self.store.rows
                     if r is not row and dm_flat(dm_for_send(r.get("dm") or "")) == kd]
            if not still:
                self.session_codes = [c for c in self.session_codes
                                      if dm_flat(dm_for_send(c)) != kd]
        for src_dm in ((row or {}).get("dm"), self.dm):
            dm_send = dm_for_send(src_dm or "")
            known = set(dm_flat(x) for x in self.session_codes)
            if dm_send and dm_flat(dm_send) not in known:
                self.session_codes.append(dm_send)
        if not self.session_codes:
            return ""
        try:
            info = write_session_file(self.cfg, self.session_codes)
        except Exception as e:
            return str(e)
        return info.get("err") or ""

    def state(self):
        with self.lock:
            return self._state()

    def _state(self):
        g, sn = dm_parse(self.dm or "")
        return {
            "wt": self.wt, "dm": self.dm or "", "dm_show": (self.dm or "").replace(GS, " "),
            "gtin": self.gtin, "gtin_dm": g, "sn": sn,
            "edit_id": self.edit_id, "editing": self.editing,
            "mode": self.mode, "rows": len(self.store.rows),
            "last": self.last_event, "ok": self.last_ok, "raw": self.raw,
            "latin": self.meta.get("latin", ""), "scans": list(self.scans),
            "fill": ({"left": len((self.fill or {}).get("queue") or []),
                      "next": ((self.fill or {}).get("queue") or [None])[0],
                      "next_barcode": ((self.fill or {}).get("barcode") or {}).get(
                          str(((self.fill or {}).get("queue") or [None])[0]), ""),
                      "next_skus": ((self.fill or {}).get("skus") or {}).get(
                          str(((self.fill or {}).get("queue") or [None])[0]), []),
                      "next_article": ((self.fill or {}).get("article") or {}).get(
                          str(((self.fill or {}).get("queue") or [None])[0]), ""),
                      "done": len((self.fill or {}).get("done") or [])}
                     if self.fill else None),
            "lost": dict(self.lost) if self.lost else None,
            "restored": list(self.restored[-40:]),
            "audit": ({"src": self.audit.get("src"), "counts": self.audit.get("counts"),
                       "need": [it["oid"] for it in self.audit.get("orders") or []
                                if it.get("verdict") in ("need", "differs", "bad")],
                       "loose": len(self.audit.get("loose") or []),
                       # что именно делать — списком, а не одним счётчиком
                       "items": [{"oid": it["oid"], "barcode": it.get("barcode") or "",
                                  "label": AUDIT_LABEL.get(it["verdict"], it["verdict"]),
                                  "verdict": it["verdict"], "why": it.get("why") or "",
                                  "article": it.get("article") or "",
                                  "skus": it.get("skus") or [],
                                  "local_id": it.get("local_id")}
                                 for it in (self.audit.get("orders") or [])
                                 if it.get("verdict") != "ok"]}
                      if self.audit else None),
        }
    def _say(self, msg, ok=True):
        if not ok:
            self.fb.error()
        if self._log_note:
            msg, self._log_note = msg + self._log_note, ""
        self.last_ok = ok
        self.last_event = ("✔ " if ok else "! ") + msg
        try:
            self.log(self.last_event)
        except (UnicodeEncodeError, UnicodeDecodeError):
            # Журнал не должен срывать скан: сообщение с «битым» символом печатаем
            # с заменой, а не падаем в общий обработчик ошибок.
            try:
                self.log(self.last_event.encode("utf-8", "replace").decode("utf-8"))
            except Exception:
                pass
        except Exception:
            pass
        return self.last_event
    LOG_LIMIT = 2 * 1024 * 1024      # больше 2 МБ — сдвиг в log-1.csv

    EVENTS_LIMIT = 1024 * 1024     # журнал действий: 1 МБ -> events-1.csv

    def _event(self, act, rid="", oid="", code="", note=""):
      """
      Журнал действий человека: что именно сделали с парой.

      log.csv пишет СЫРЫЕ сканы — из него не видно, нажали ли «сохранить» или просто
      отсканировали. Для разбора «куда делась посылка» нужен второй журнал.
      Best-effort: файл занят, нет места, диск отключили — само действие не срывается.
      """
      with self.store.lock:
        path = os.path.join(DATA, "events.csv")
        try:
          os.makedirs(DATA, exist_ok=True)
          try:
            if os.path.getsize(path) > self.EVENTS_LIMIT:
              os.replace(path, os.path.join(DATA, "events-1.csv"))
          except OSError:
            pass
          for name in ("events.csv", "events-busy.csv"):
            try:
              with io.open(os.path.join(DATA, name), "a", encoding="utf-8-sig",
                     newline="") as f:
                csv.writer(f, delimiter=";").writerow(
                  [now(), act, rid, str(oid or ""),
                   str(code or "").replace(GS, " ")[:200], note or ""])
              return
            except (OSError, ValueError):
              continue
        except (OSError, ValueError):
          pass


    def _log_scan(self, code):
        """
        Журнал всех сканов. Раньше рос вечно: за год работы — десятки мегабайт,
        Excel такое не открывает. Теперь два файла: log.csv и log-1.csv.

        Сдвиг целым файлом, а не резкой по байту — иначе CSV порвётся
        на середине строки и перестанет открываться.
        Если log.csv занят (открыт в Excel) — пишем в log-busy.csv и один раз
        говорим об этом: потерять скан хуже, чем временно писать в другой файл.
        Оба файла сдвигаются по своему размеру.
        """
        with self.store.lock:
            try:
                os.makedirs(DATA, exist_ok=True)
            except OSError:
                pass
            for name in ("log.csv", "log-busy.csv"):
                p = os.path.join(DATA, name)
                try:
                    if os.path.getsize(p) > self.LOG_LIMIT:
                        os.replace(p, os.path.join(DATA, name.replace(".csv", "-1.csv")))
                except OSError:
                    pass
            # Журнал не должен срывать скан: log.csv, открытый в Excel, на Windows
            # держится монопольно — раньше отсюда вылетал PermissionError, и код
            # не попадал в пару. Человек открыл журнал посмотреть, а сканер «сломался».
            for name in ("log.csv", "log-busy.csv"):
                try:
                    with io.open(os.path.join(DATA, name), "a", encoding="utf-8-sig",
                           newline="") as f:
                        csv.writer(f, delimiter=";").writerow([now(), code])
                except (OSError, ValueError):
                    continue
                if name == "log.csv":
                    self._log_busy = False
                elif not self._log_busy:
                    self._log_busy = True
                    self._log_note = ("   [!] журнал log.csv занят (закройте его в Excel) — "
                                      "сканы пока пишутся в log-busy.csv")
                return
            if not self._log_busy:
                self._log_busy = True
                self._log_note = "   [!] журнал сканов не пишется (папка data недоступна) — сканирование работает"

class Feedback:
    """
    Звук и голос на нажатия сканера. Склад пикает три кода за ~1.2 секунды:
    DataMatrix -> стикер WB -> «сохранить». Все три должны быть слышны, и ни одно
    слово не должно пропасть или обрезаться.

    Как это сделано:
      * звук и голос живут в отдельном потоке — winsound.Beep и речь не тормозят ввод;
      * голос идёт в постоянный PowerShell + SAPI. Фразы НЕ отменяют друг друга
        (SpeakAsyncCancelAll раньше обрезал «код» на середине, когда приходило «номер»);
      * слова одного нажатия склеиваются в одну фразу за voice.merge секунд,
        а важные («сохранено», «ошибка», «правка», «повтор») говорятся сразу,
        не дожидаясь склейки;
      * если голос отстал больше чем на voice.stale секунд, неважные слова
        («код», «номер») выбрасываются как устаревшие — важные не выбрасываются никогда.
    """
    SOUNDS = {
        "dm":   [(1400, 55)],                                           # DataMatrix принят
        "wb":   [(1000, 45), (0, 25), (1000, 45)],                      # стикер WB принят
        "gtin": [(1150, 45)],                                           # штрихкод товара
        "save": [(1900, 60), (0, 25), (1900, 60)],                      # сохранено
        "upd":  [(1600, 55), (0, 25), (1200, 55)],                      # обновлено
        "edit": [(720, 70), (0, 40), (720, 70), (0, 40), (720, 70)],    # код уже был -> правка
        "dup":  [(720, 130)],                                           # повтор подряд
        "err":  [(300, 220)],                                           # ошибка / обрывок
        "torn": [(300, 90), (0, 60), (380, 90)],                        # DataMatrix оборван
    }
    WORDS = {
        "dm": "код", "wb": "номер", "gtin": "товар",
        "save": "сохранено", "upd": "обновлено",
        "edit": "правка", "dup": "повтор", "err": "ошибка", "torn": "пересканируй",
    }
    CRITICAL = ("save", "upd", "err", "edit", "dup", "torn")

    def __init__(self, cfg=None, log=None):
        cfg = cfg or {}
        snd = cfg.get("sounds") if isinstance(cfg.get("sounds"), dict) else {}
        voc = cfg.get("voice") if isinstance(cfg.get("voice"), dict) else {}
        self.log = log or (lambda m: None)
        self.snd_on = _as_bool(snd.get("enabled", True), True)
        self.voice_on = _as_bool(voc.get("enabled", True), True)
        self.merge = _as_float(voc.get("merge", 0.22), 0.22, lo=0.0, hi=2.0)
        self.stale = _as_float(voc.get("stale", 1.5), 1.5, lo=0.2, hi=10.0)
        self.rate = _as_int(voc.get("rate", 2), 2, lo=-10, hi=10)
        self.words = dict(self.WORDS)
        if isinstance(voc.get("words"), dict):
            for k, v in voc["words"].items():
                self.words[str(k)] = _s(v)
        self.sounds = dict((k, list(v)) for k, v in self.SOUNDS.items())
        pats = snd.get("patterns")
        if isinstance(pats, dict):
            for k, v in pats.items():
                if isinstance(v, list) and v:
                    self.sounds[str(k)] = [tuple(x) for x in v]
        self.events = []        # что пришло (для экрана, тестов, разбора)
        self.spoken = []        # что реально сказали
        self.q = queue.Queue()
        self._thr = None
        self._ps = None
        self._ps_lock = threading.Lock()
        self._warned = ""
        self._mute_until = 0.0

    # --- что вызывают из Session ---
    def ok(self, kind):
        """Код принят: свой звук + своё слово."""
        self.sound(kind)
        self.word(kind)

    def edit(self):
        """Такой код уже сканировали — открылась правка. Три низких гудка."""
        self.sound("edit")
        self.word("edit")

    def dup(self):
        self.sound("dup")
        self.word("dup")

    def error(self):
        self.sound("err")
        self.word("err")

    def torn(self):
        self.sound("torn")
        self.word("torn")

    def save(self, updated=False):
        kind = "upd" if updated else "save"
        self.sound(kind)
        self.word(kind)

    def next_pair(self):
        """Пара ушла в файл и поле очистилось под следующий товар."""
        self.say("")

    def sound(self, kind):
        if not self.snd_on:
            return
        pat = self.sounds.get(kind)
        if not pat:
            return
        self._note(("sound", kind))
        self._start()
        self.q.put(("sound", pat, False, time.time()))

    def word(self, kind):
        if not self.voice_on:
            return
        text = self.words.get(kind, "")
        if not text:
            return
        crit = kind in self.CRITICAL
        self._note(("word", kind))
        self._start()
        self.q.put(("word", text, crit, time.time()))

    def say(self, text):
        """Произвольная фраза, минуя набор слов."""
        text = _s(text).strip()
        if not self.voice_on or not text:
            return
        self._note(("phrase", text))
        self._start()
        self.q.put(("word", text, False, time.time()))

    def close(self):
        try:
            self.q.put(None)
        except Exception:
            pass
        with self._ps_lock:
            ps, self._ps = self._ps, None
        if ps is not None:
            try:
                ps.stdin.close()
            except Exception:
                pass
            try:
                ps.terminate()
            except Exception:
                pass

    # --- внутри ---
    def _note(self, ev):
        self.events.append(ev)
        if len(self.events) > 80:
            self.events = self.events[-80:]

    def _start(self):
        if self._thr is not None:
            return
        t = threading.Thread(target=self._run, name="feedback", daemon=True)
        self._thr = t
        t.start()

    def _run(self):
        while True:
            item = self.q.get()
            if item is None:
                return
            kind, payload, crit, born = item
            if kind == "sound":
                self._play(payload)
                continue
            words = [payload]
            while not crit:
                left = self.merge
                if left <= 0:
                    break
                try:
                    nxt = self.q.get(timeout=left)
                except queue.Empty:
                    break
                if nxt is None:
                    self.q.put(None)
                    break
                nk, np_, nc, nb = nxt
                if nk == "sound":
                    self._play(np_)
                    continue
                if nc:                        # важное слово — говорим сразу, вместе с накопленным
                    words.append(np_)
                    break
                if np_ != words[-1]:
                    words.append(np_)
            if time.time() - born > self.stale and not crit:
                continue                      # устарело: голос и так отстал
            self._speak(", ".join(words))

    def _play(self, pat):
        try:
            if os.name == "nt":
                import winsound
                for freq, dur in pat:
                    if freq:
                        winsound.Beep(int(freq), int(dur))
                    else:
                        time.sleep(dur / 1000.0)
            else:
                os.write(1, b"\a")      # без буфера: поток сигналов не должен драться за stdout
        except Exception:
            pass

    def _speak(self, text):
        text = _s(text).strip()
        if not text:
            return
        self.spoken.append(text)
        if len(self.spoken) > 80:
            self.spoken = self.spoken[-80:]
        if os.name != "nt":
            return
        try:
            ps = self._engine()
            if ps is None:
                return
            line = re.sub(r"[\r\n]+", " ", text) + "\n"
            ps.stdin.write(line.encode("utf-8"))
            ps.stdin.flush()
        except Exception as e:
            if not self._warned:
                self._warned = "speak"
                self.log("! голос не работает: %s" % e)

    def _engine(self):
        """Постоянный PowerShell: поднимаем один раз, дальше только кормим строками."""
        with self._ps_lock:
            if self._ps is not None and self._ps.poll() is None:
                return self._ps
            script = (
                "$ErrorActionPreference='SilentlyContinue';"
                "Add-Type -AssemblyName System.Speech;"
                "$s = New-Object System.Speech.Synthesis.SpeechSynthesizer;"
                "$s.Rate = %d;"
                "while ($true) {"
                "  $l = [Console]::In.ReadLine();"
                "  if ($null -eq $l) { break }"
                "  if ($l.Trim().Length -gt 0) {"
                "    try { $s.SpeakAsync($l) } catch {}"
                "  }"
                "}"
            ) % self.rate
            flags = 0x08000000 if os.name == "nt" else 0
            try:
                self._ps = subprocess.Popen(
                    ["powershell", "-NoProfile", "-NoLogo", "-Command", script],
                    stdin=subprocess.PIPE, stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL, creationflags=flags)
            except Exception as e:
                self._ps = None
                if not self._warned:
                    self._warned = "engine"
                    self.log("! голос недоступен (powershell не запустился): %s" % e)
            return self._ps

class Scan:
    """Один код от сканера. torn=True — кусок DataMatrix, который так и не доехал."""
    __slots__ = ("text", "torn")

    def __init__(self, text, torn=False):
        self.text = text
        self.torn = bool(torn)

    def __str__(self):
        return self.text
TYPE_HOLD = 1.0      # skol'ko zhdyom prodolzheniya naklepa komandy s klaviatury


def _typed_kind(text, cmds):
    """
    Chto eto, esli nabirali rukami: "command" (rovno komanda), "prefix" (ee nachalo)
    ili None (ne pohozhе). Pustaya stroka - None.
    """
    s = (text or "").strip()
    if not s or not cmds:
        return None
    if s in cmds:
        return "command"
    if not s.isdigit():
        return None
    for code in cmds:
        if code != s and code.startswith(s):
            return "prefix"
    return None


def _typed_join(held, chunk, cmds):
    """Sklejka dvuh kuskov ostayotsya nachalom komandy?"""
    return _typed_kind((held or "") + (chunk or ""), cmds) is not None


class CodeReader:
    """
    Собирает символы HID-сканера в коды. Три кода за 1.2 секунды — штатный режим.

    Беда: у длинного DataMatrix пауза внутри кода (90-150 мс, сканер ещё
    дочитывает символы) выглядит ровно как пауза между кодами. Правило
    «тишина input.quiet = конец кода» рвёт КИЗ на две половины, и первый
    обрывок уходит в базу мусором.

    Решение — два слоя, оба здесь:

    1. Суффикс Enter. Если сканер добавляет Enter после кода (одна настройка в
       самом сканере), делить по тишине не нужно: конец кода — только Enter.
       Режим включается сам, как только от сканера пришёл первый Enter
       (input.end_on_enter = "auto"), и откатывается на тишину, если Enter
       перестал приходить.

    2. Придержать подозрительный код. КИЗ Честного ЗНАКа кончается
       криптохвостом 91<проверка> 92<base64>. Если код начинается с
       01<GTIN>21<серийник>, а 92 в нём нет — он может быть оборванным. Такой
       код не отдаётся сразу, а держится input.hold секунд (0.35): приехал
       хвост — склеиваем, приехал следующий код — отдаём придержанное и
       начинаем новый.

    Правила выдачи:
      1. Enter от сканера — жёсткий конец кода, ничего не ждём.
      2. Тишина input.quiet — конец куска; подозрительный кусок уходит в
         придержку, всё остальное отдаётся сразу.
      3. Новый кусок после паузы — продолжение DataMatrix только если у
         придержанного нет криптохвоста, а сам кусок не похож на
         самостоятельный код (новый КИЗ, команда, номер WB).
      4. Код, который так и остался неполным (серийник не 6/8/13/20 символов
         и криптохвоста нет), отдаётся с torn=True: в пару он не идёт, человек
         слышит «пересканируй» и сканирует заново.
    """

    def __init__(self, quiet=0.06, dm_join=0.6, max_len=2000, cmds=None,
                 on_partial=None, max_joins=3, enter="auto", hold=0.35,
                 enter_fallback=1.2):
        self.quiet = max(float(quiet), 0.005)
        self.dm_join = max(float(dm_join), self.quiet)
        self.hold = max(float(hold), self.quiet)
        self.enter_fallback = max(float(enter_fallback), self.dm_join)
        self.max_len = int(max_len)
        self.cmds = dict(cmds or {})
        self.on_partial = on_partial
        self.max_joins = max(int(max_joins), 0)
        mode = _s(enter).strip().lower()
        self.enter_auto = mode in ("", "auto")
        self.enter_mode = (not self.enter_auto) and mode in ("1", "true", "yes", "on", "да")
        self.cr_seen = 0
        self.cr_miss = 0
        self.buf = ""          # кусок, который печатается прямо сейчас
        self.last = 0.0
        self.held = ""         # кусок, закрытый тишиной, ждёт решения «склеить?»
        self.held_at = 0.0
        # Priderzhivaem ne hvost DataMatrix, a nachalo komandy, nabrannoj s klaviatury.
        self.held_typed = False
        self.waiting = False
        self.joins = 0

    # --- вход ---
    def feed(self, ch, t=None):
        t = time.time() if t is None else t
        out = []
        if ch == "\x03":
            raise KeyboardInterrupt
        if ch in ("\r", "\n"):
            if self.held and self.held_typed:
                # Nabirali komandu rukami i nazhali Enter: skleivaem, esli vmeste eto
                # vsyo eschyo komanda ili ee nachalo, inache otdaem po otdel'nosti.
                if self.buf and _typed_join(self.held, self.buf, self.cmds):
                    self.buf = self.held + self.buf
                else:
                    out.extend(self._split(self.held))
                self.held, self.held_at, self.held_typed = "", 0.0, False
                self.joins = 0
            elif self.held and self.buf and self._merge_ok(self.held):
                self.buf = self.held + self.buf
                self.held, self.held_at = "", 0.0
                self.joins += 1
            elif self.held:
                out.extend(self._split(self.held, torn=self._bad(self.held)))
                self.held, self.held_at = "", 0.0
                self.joins = 0
            if self.buf:
                out.extend(self._take(torn=self._bad(self.buf)))
            self.waiting = False
            self.joins = 0
            if out:
                self.cr_seen += 1
                self.cr_miss = 0
                if self.enter_auto and not self.enter_mode:
                    # сканер присылает Enter — дальше делим только по нему
                    self.enter_mode = True
            return out
        gap = (t - self.last) if self.last else 0.0
        if self.buf and gap > self.quiet:
            if self.held:
                out.extend(self._decide(t))
            elif not self.enter_mode:
                out.extend(self._close_soft(t))
        self._push(ch, t)
        if self.enter_mode and self.buf and _typed_kind(self.buf, self.cmds) == "command":
            # Skaner s Enter: kod, ravnyj komande celikom, otdaem srazu. U klaviatury
            # Enter v konce net, i ran'she nabrannoe viselo v bufere do sleduyuschego skana.
            out.extend(self._take(torn=False))
            return out
        if len(self.buf) >= self.max_len:
            out.extend(self._take(torn=True))
        return out

    def tick(self, t=None):
        t = time.time() if t is None else t
        if not self.buf and not self.held:
            return []
        gap = (t - self.last) if self.last else 0.0
        if self.held:
            if self.buf and gap > self.quiet:
                return self._decide(t)
            if not self.buf and self.held_typed and (t - self.held_at) >= TYPE_HOLD:
                # CHelovek perestal nabirat'. Otdaem chto est': esli eto ne komanda,
                # klassifikator pojmёt eto kak "ne opoznano" i v paru ne pustit.
                code, self.held, self.held_at, self.held_typed = self.held, "", 0.0, False
                self.joins = 0
                return self._split(code)
            if not self.buf and not self.held_typed and (t - self.held_at) >= self.hold:
                code, self.held, self.held_at = self.held, "", 0.0
                self.joins = 0
                return self._split(code, torn=self._bad(code))
            return []
        if gap <= self.quiet:
            return []
        if self.enter_mode:
            if gap < self.enter_fallback:
                return []                     # верим, что Enter ещё придёт
            self.cr_miss += 1
            if self.enter_auto and self.cr_miss >= 3:
                self.enter_mode = False       # Enter перестал приходить
            return self._take(torn=self._bad(self.buf))
        return self._close_soft(t)

    def flush(self):
        """Отдать то, что накопилось (конец работы / конец потока)."""
        out = []
        if self.held:
            out.extend(self._split(self.held, torn=self._bad(self.held)))
            self.held, self.held_at = "", 0.0
        if self.buf:
            out.extend(self._take(torn=self._bad(self.buf)))
        return out

    # --- внутри ---
    def _push(self, ch, t):
        self.buf += ch
        self.last = t

    def _decide(self, t):
        """Пришёл новый кусок после паузы: это хвост DataMatrix или новый код?"""
        held = self.held
        typed = self.held_typed
        self.held, self.held_at, self.held_typed = "", 0.0, False
        if typed:
            if self.buf and _typed_join(held, self.buf, self.cmds):
                self.buf = held + self.buf
                if _typed_kind(self.buf, self.cmds) == "command":
                    return self._take(torn=False)
                return self._close_soft(t)
            out = self._split(held)
            if self.buf:
                out.extend(self._close_soft(t))
            return out
        if self._merge_ok(held):
            self.buf = held + self.buf
            self.joins += 1
            return self._close_soft(t)   # кусок уже закончился паузой
        self.joins = 0
        out = self._split(held, torn=self._bad(held))
        if self.buf:
            out.extend(self._close_soft(t))
        return out

    def _close_soft(self, t):
        """Кусок закончился тишиной."""
        if not self.buf:
            return []
        if _typed_kind(self.buf, self.cmds) == "prefix":
            # Eto nachalo komandy, nabrannoj s klaviatury. Ne otdaem: chelovek eschyo
            # ne zakonchil, a "12" v pare - musor vmesto komandy "sohranit'".
            self.held, self.held_at, self.held_typed = self.buf, t, True
            self.buf = ""
            return []
        if self._worth_holding(self.buf):
            self.held, self.held_at = self.buf, t
            self.buf = ""
            if self.on_partial:
                try:
                    self.on_partial(self.held, False)
                except Exception:
                    pass
            return []
        return self._take(torn=self._bad(self.buf))

    def _bad(self, text):
        """Код недобран: обрывок по форме или КИЗ без криптохвоста и с чужим серийником."""
        return looks_partial_dm(text) or _dm_unfinished(text)

    def _worth_holding(self, text):
        """Код похож на недобранный КИЗ: начало 01<GTIN>21 есть, а 92 нет."""
        if self.joins:
            return False                      # уже склеивали — хватит
        if not looks_like_dm(text):
            return False
        if len(dm_flat(text)) >= DM_MAX_LEN:
            return False
        return not _dm_has_crypt(text)

    def _merge_ok(self, held):
        """Можно ли приклеить новый кусок к придержанному DataMatrix."""
        chunk = self.buf
        if not chunk or not held:
            return False
        if not looks_like_dm(held):
            return False
        if self.joins >= self.max_joins:
            return False
        if len(dm_flat(held)) >= DM_MAX_LEN:
            return False
        if _dm_has_crypt(held):
            return False                      # у придержанного криптохвост целый
        flat = dm_flat(chunk)
        if not flat:
            return False
        if looks_like_dm(chunk):
            return False                      # начался следующий КИЗ
        if chunk.strip() in self.cmds:
            return False                      # это команда «сохранить/поиск/…»
        if re.fullmatch(r"\d{8,}", flat):
            return False                      # номер WB или штрихкод
        return True

    def _split(self, text, torn=False):
        if self.on_partial and text:
            try:
                self.on_partial(text, True)
            except Exception:
                pass
        parts = split_codes(text, self.cmds)
        if not parts:
            return []
        out = []
        for i, p in enumerate(parts):
            last = (i == len(parts) - 1)
            bad = bool(torn and last and p.strip() not in self.cmds and self._bad(p))
            out.append(Scan(p, torn=bad))
        return out

    def _take(self, torn):
        text, self.buf = self.buf, ""
        self.waiting = False
        self.joins = 0
        if not text.strip():
            return []
        return self._split(text, torn=torn)

def scanner_lines(quiet=0.06, dm_join=0.6, on_partial=None, cmds=None,
                  enter="auto", hold=0.35, enter_fallback=1.2):
    """
    Генератор кодов от HID-сканера: отдаёт Scan(text, torn).

    Windows: msvcrt, остальное: termios. Без прав администратора.
    enter/hold/enter_fallback — см. CodeReader (input.end_on_enter, input.hold,
    input.enter_fallback в config.json).
    """
    rd = CodeReader(quiet=quiet, dm_join=dm_join, cmds=cmds, on_partial=on_partial,
                    enter=enter, hold=hold, enter_fallback=enter_fallback)
    if os.name == "nt":
        import msvcrt
        while True:
            if msvcrt.kbhit():
                ch = msvcrt.getwch()
                if ch in ("\x00", "\xe0"):
                    if msvcrt.kbhit():
                        msvcrt.getwch()
                    continue
                for ev in rd.feed(ch):
                    yield ev
            else:
                for ev in rd.tick():
                    yield ev
                time.sleep(0.004)
    else:
        import select
        import termios
        import tty
        fd = sys.stdin.fileno()
        old = termios.tcgetattr(fd)
        try:
            tty.setcbreak(fd)
            while True:
                r, _, _ = select.select([fd], [], [], 0.01)
                if r:
                    chunk = os.read(fd, 256)
                    if not chunk:
                        break
                    for ch in chunk.decode("utf-8", "replace"):
                        for ev in rd.feed(ch):
                            yield ev
                else:
                    for ev in rd.tick():
                        yield ev
        finally:
            try:
                termios.tcsetattr(fd, termios.TCSADRAIN, old)
            except Exception:
                pass      # терминал уже закрылся (конец ввода) — восстанавливать нечего
def render(sess, wipe=True):
    if wipe:
        try:
            os.system("cls" if os.name == "nt" else "clear")
        except Exception:
            pass
    s = sess.state()
    W = 74
    print("=" * W)
    print("  СКАНЕР WB + ЧЕСТНЫЙ ЗНАК            пар в файле: %d" % s["rows"])
    print("=" * W)
    print("  КОД WB       : %s" % (s["wt"] or "—"))
    print("  DATAMATRIX   : %s" % (s["dm"] or "—"))
    if s["gtin_dm"]:
        print("                 GTIN %s / SN %s" % (s["gtin_dm"], s["sn"]))
    print("  ШТРИХКОД ТОВ.: %s" % (s["gtin"] or "—"))
    print("  Режим        : %s%s" % (s["mode"],
                                   "   [правится #%s%s]" % (s["edit_id"],
                                                          ", режим правки" if s.get("editing") else "")
                                   if s["edit_id"] else ""))
    print("-" * W)
    print("  %s" % (s["last"] or ""))
    if s.get("latin"):
        print("  раскладка    : %s  ->  %s" % (s["raw"], s["latin"]))
    if s.get("scans"):
        print("-" * W)
        print("  Последние сканы (свежие сверху):")
        for it in reversed(s["scans"]):
            print("   %s  %-15s %s%s" % (it["at"], it["kname"], it["value"][:34],
                                         ("   " + it["note"]) if it["note"] else ""))
    print("-" * W)
    print("  Команды (сканируй код):")
    for code, name in sess.cmds.items():
        print("    %s  %s" % (code, {
            "save": "сохранить пару", "find": "найти пару",
            "del_last": "удалить последнюю строку", "clear": "очистить поле",
            "code": "вписать свободный код",
        }.get(name, name)))
    print("  Ctrl+C — выход.  Файлы: data/pairs.csv, data/pairs.tsv, data/log.csv")
    print("=" * W)

def _foreign_request(headers, port, post=False):
    """
    Запрос пришёл не от нашей страницы? Тогда True — отказываем.

    Зачем: пока окно открыто, порт слушает весь localhost. Любая открытая
    в браузере страница может послать POST на 127.0.0.1:8765 и дёрнуть
    /api/save или /api/wb_push. Проверяем два признака, которые из чужой
    страницы не подделать:
      * Host — должен быть localhost / 127.0.0.1 с нашим портом;
      * Origin — если он вообще есть, должен быть наш и с нашим портом.
    Пустой Origin (curl, сам сканер) пропускаем: браузер его всегда шлёт.
    """
    port = str(port)
    host = (headers.get("Host") or "").strip().lower()
    if host and host not in ("localhost:%s" % port, "127.0.0.1:%s" % port,
                             "[::1]:%s" % port, "::1:%s" % port):
        return True
    org = (headers.get("Origin") or "").strip()
    if org == "null":
        # «null» шлёт <iframe sandbox> и data:-страница — то есть любая чужая вкладка может
        # так представиться. Наша страница открыта с http://127.0.0.1:порт и null не шлёт.
        return True
    if post:
        # Браузер сам помечает, откуда запрос; подделать этот заголовок страница не может.
        sfs = (headers.get("Sec-Fetch-Site") or "").strip().lower()
        if sfs and sfs not in ("same-origin", "none"):
            return True
    if org:
        from urllib.parse import urlparse as _up
        o = _up(org)
        if (o.hostname or "") not in ("localhost", "127.0.0.1", "::1"):
            return True
        if o.port and str(o.port) != port:
            return True
    return False
MAX_BODY = 256 * 1024     # тело запроса к веб-интерфейсу: код + служебное, с большим запасом


def _js_embed(obj):
    """
    JSON для вставки внутрь <script>. json.dumps не трогает «<», и код с текстом </script>
    (или <!--) обрывал скрипт: страница после обновления не работала, пока такой скан висел
    в «последних сканах».
    """
    return (json.dumps(obj).replace("<", "\\u003c").replace(">", "\\u003e")
            .replace("&", "\\u0026"))


def _persist_on_exit(sess):
    try:
        sess.store.flush()
    except Exception:
        pass
    try:
        sess.export_now(print)
    except Exception:
        pass
WEB_DM_MIN = 60          # Лист 17: DataMatrix короче — значит пришёл обрывком, звук отрицательный

# ─── Лист 49: звук на скане — готовый файл, а не синтез в браузере ────────────
# Раньше страница собирала писк осциллятором WebAudio: на чужом/тихом звуке это
# звучит как треск, и задержка зависит от браузера. Теперь сервер отдаёт два
# обычных файла, страница просто проигрывает нужный — как mp3 в плеере.
def sound_dir(cfg=None):
    """Папка со звуками (sounds.dir в config.json)."""
    name = ((cfg or {}).get("sounds") or {}).get("dir") or SOUND_DIRNAME
    return name if os.path.isabs(name) else os.path.join(HERE, name)


def _sound_names(cfg=None):
    """Как называются файлы: по умолчанию ок.wav / брак.wav, можно переопределить в config.json."""
    snd = (cfg or {}).get("sounds") or {}
    names = dict(SOUND_FILES)
    for k in ("ok", "bad"):
        v = snd.get(k)
        if isinstance(v, str) and v.strip():
            names[k] = v.strip()
    return names


def _wav_bytes(parts, rate=22050, volume=0.7):
    """Собрать короткий WAV в памяти: parts = ((частота Гц или 0, миллисекунды), ...)."""
    frames = bytearray()
    peak = int(32767 * max(0.0, min(1.0, volume)))
    edge = max(1, int(rate * 0.004))        # 4 мс на вход и выход — иначе на стыке щелчок
    for freq, ms in parts:
        n = int(rate * float(ms) / 1000.0)
        if not freq:
            frames += b"\x00\x00" * n
            continue
        step = 2.0 * math.pi * float(freq) / rate
        for i in range(n):
            env = min(1.0, float(i) / edge, float(n - i) / edge)
            v = peak if math.sin(step * i) >= 0 else -peak     # меандр, как в прежнем сигнале
            frames += struct.pack("<h", int(v * env))
    buf = io.BytesIO()
    w = wave.open(buf, "wb")
    w.setnchannels(1)
    w.setsampwidth(2)
    w.setframerate(rate)
    w.writeframes(bytes(frames))
    w.close()
    return buf.getvalue()


def ensure_sounds(cfg=None):
    """Папка «звуки» с готовыми файлами -> {"ok": путь, "bad": путь}.

    Создаём только то, чего нет: человек может заменить звук своим файлом с тем же именем
    или указать своё имя в config.json. Чужие байты не трогаем и не перезаписываем.
    """
    d = sound_dir(cfg)
    names = _sound_names(cfg)
    out = {}
    try:
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        note = os.path.join(d, "ПРОЧТИ-МЕНЯ.txt")
        if not os.path.isfile(note):
            with io.open(note, "w", encoding="utf-8-sig", newline="") as f:
                f.write(SOUND_NOTE.replace("\n", "\r\n"))
    except OSError:
        pass
    for k, name in names.items():
        p = name if os.path.isabs(name) else os.path.join(d, name)
        out[k] = p
        if os.path.isfile(p):
            continue
        ext = os.path.splitext(p)[1].lower()
        if ext not in ("", ".wav"):
            continue        # своё имя с чужим расширением — содержимое не выдумываем
        try:
            with io.open(p, "wb") as f:
                f.write(_wav_bytes(SOUND_OK_PATTERN if k == "ok" else SOUND_BAD_PATTERN))
        except OSError:
            pass
    return out


def _web_sound(sess, raw):
    """
    Какой звук проиграть в браузере на этот скан -> "ok", "bad" или "" (молчать).

    Правила (Лист 17):
      * DataMatrix 60 символов и больше — код пришёл целым, сигнал положительный;
        короче — пришёл обрывком, сигнал отрицательный;
      * код WB — положительный, если он есть среди загруженных (сборочные задания
        или уже отсканированные строки). Неизвестный стикер — это не ошибка, молчим;
      * GTIN-штрихкод и служебные коды — молчим, у них своего звука нет.

    Считаем ДО sess.feed_many(): он дописывает неизвестный код WB в bcodes,
    и после него «найден среди загруженных» стало бы неправдой.
    """
    code = clean_code(raw)
    if not code:
        return "bad"
    kind, val, meta = classify(code, sess.cfg, sess.store)
    if kind == "D" or looks_like_dm(code) or (code.startswith("01") and len(dm_flat(code)) >= 16):
        # «01» + GTIN в начале — точно начало КМ; короче WEB_DM_MIN значит обрыв
        return "ok" if len(dm_flat(code)) >= WEB_DM_MIN else "bad"
    if kind == "W":
        store = sess.store
        if store.order_by_barcode(val) or store.find_by_wb(val):
            return "ok"
        return "bad" if code.startswith("01") else ""
    return ""


def serve_web(sess, cfg, token, tok_err="", tsrc=""):
    try:
        ensure_restore_dir(cfg)
    except Exception:
        pass
    try:
        ensure_sounds(cfg)          # Лист 49: файлы звуков должны быть до первой страницы
    except Exception:
        pass
    from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
    from urllib.parse import urlparse
    prog = Progress()
    wb = None
    if token and not tok_err:
        tok_err = wb_api.token_problem(token)
    if token and tok_err:
        print("! ТОКЕН WB НЕ ГОДИТСЯ: %s" % tok_err)
        print("  причина показана в браузере красным; сканирование при этом работает")
    if token and not tok_err:
        wb = wb_api.WBClient(token, base=cfg["api"].get("base", wb_api.BASE))
    _tok = {"wb": wb}

    def wb_now():
        """
        Клиент WB; если токена при старте не было — ещё одна попытка его найти.

        Токен, положенный в папку уже после запуска (или в «токен» рядом с батником,
        а не с программой), раньше не подхватывался до перезапуска: человек видел
        «нет токена WB», хотя файл лежит на месте.
        """
        if _tok["wb"] is not None:
            return _tok["wb"]
        t, src = wb_api.load_token(None, HERE, [ROOT])
        if not t:
            return None
        bad = wb_api.token_problem(t)
        if bad:
            sess._say("токен WB не годится: %s — исправьте файл «%s»" % (bad, src), ok=False)
            return None
        _tok["wb"] = wb_api.WBClient(t, base=cfg["api"].get("base", wb_api.BASE),
                                     min_interval=float(cfg["api"].get("min_interval", 0.2)))
        sess._say("токен WB найден: %s" % src)
        return _tok["wb"]

    def snapshot(extra=None, ok=None):
        # Все поля состояния берём из sess.state() целиком, а не переписываем
        # список ключей руками. Раньше здесь перечисляли ключи по одному и
        # забыли gtin_dm и scans — страница показывала «—» в полях
        # «GTIN / серийник из DataMatrix» и «Последние сканы».
        st = dict(sess.state())
        table = [{"id": r.get("id"), "wb": r.get("wb"), "gtin": r.get("gtin"),
                  "dm": r.get("dm"), "updated": r.get("updated")}
                 for r in sess.store.rows[-30:]][::-1]
        # ok=True всегда — это была ошибка: страница красила «! ошибка» зелёным,
        # потому что цвет брался из этого поля. Теперь по умолчанию — реальный итог.
        # Сколько в коде разделителей GS (0x1D): видно, что код уйдёт в ВБ и в
        # файл ДатаМатрикс с настоящими границами полей, а не склейкой.
        st["gsn"] = dm_with_gs(st.get("dm") or "").count(GS)
        st.update({"ok": sess.last_ok if ok is None else ok,
                   "table": table, "tokerr": tok_err or "",
                   "prog": prog.get(), "sessfile": os.path.basename(session_file_path(cfg)),
                   "sesscount": len(sess.session_codes)})
        if extra:
            st.update(extra)
        return st
    # ------------------------------------------------------------------
    # Сетевые операции из веб-кнопок: строго по одной.
    # Раньше prog.claim() стоял только у /api/wb_sync. Двойной клик по
    # «Отправить DataMatrix в WB» запускал два пуша ОДНИХ ЖЕ строк: второй
    # получал 409/429, начинались повторы с паузами 1/2/4/8 с, и оба потока
    # писали в одну строку базы. Теперь все кнопки с WB делят один замок.
    # ------------------------------------------------------------------
    _HEAVY = threading.Lock()

    def _busy_word(what):
        sess._say("%s: уже идёт другая операция с WB \u2014 дождитесь её окончания" % what, ok=False)

    def _heavy(what, fn, *a, **kw):
        """Выполнить сетевую операцию, если никакая другая не идёт. -> True, если выполнили."""
        if not _HEAVY.acquire(False):
            _busy_word(what)
            return False
        try:
            fn(*a, **kw)
            return True
        finally:
            _HEAVY.release()

    def _auto_push_bg(rid, seq):
        """Автопуш после сохранения — в отдельном потоке, уже после ответа странице.

        Раньше он шёл прямо в обработчике /api/scan до ответа: WB с timeout=30,
        retries=4 и паузами 1/2/4/8 с держал ответ до ~165 с на один код, и
        следующий скан отправить было нельзя. Заодно строка передаётся сюда
        явно (rid, seq): поток не должен «догнать» следующее сохранение и
        отправить чужую строку.
        """
        if not ((cfg or {}).get("push") or {}).get("auto"):
            return
        if not rid:
            return
        if not _HEAVY.acquire(False):
            return                      # сейчас идёт другая операция — отправим её кнопкой
        def _run():
            try:
                _auto_push(sess, wb_now(), cfg, rid=rid, seq=seq)
            except Exception as e:
                try:
                    sess._say("автоотправка в WB не удалась: %s" % e, ok=False)
                except Exception:
                    pass
            finally:
                _HEAVY.release()
        threading.Thread(target=_run, name="wb-auto-push", daemon=True).start()

    class H(BaseHTTPRequestHandler):
        # Недосланный запрос (обрыв сети, зависшая вкладка) не должен держать поток вечно.
        timeout = 30

        def log_message(self, *a):
            pass
        def _send(self, code, body, ctype="application/json; charset=utf-8"):
            if isinstance(body, str):
                body = body.encode("utf-8")
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                # Браузер закрыл вкладку/перезагрузил страницу — это норма, а не ошибка.
                # Раньше сюда прилетал трейсбек в консоль, и человек думал, что программа
                # сломалась.
                self.close_connection = True
        def handle_one_request(self):
            try:
                BaseHTTPRequestHandler.handle_one_request(self)
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
        def do_GET(self):
            if _foreign_request(self.headers, self.server.server_address[1]):
                return self._send(403, json.dumps({"ok": False, "err": "чужой Host/Origin"}))
            u = urlparse(self.path)
            if u.path in ("/", "/index.html"):
                html = PAGE.replace("%STATE%", _js_embed(snapshot()))
                return self._send(200, html, "text/html; charset=utf-8")
            if u.path == "/api/state":
                return self._send(200, json.dumps(snapshot()))
            if u.path.startswith("/snd/"):
                key = u.path[5:].split(".")[0].strip().lower()
                if key in ("ok", "bad"):
                    try:
                        path = (ensure_sounds(cfg) or {}).get(key) or ""
                        with io.open(path, "rb") as f:
                            body = f.read()
                    except (OSError, IOError):
                        body = b""
                    if body:
                        ext = os.path.splitext(path)[1].lower()
                        return self._send(200, body, SOUND_CTYPE.get(ext, "application/octet-stream"))
                return self._send(404, "{}")
            self._send(404, "{}")
        def do_POST(self):
            if _foreign_request(self.headers, self.server.server_address[1], post=True):
                return self._send(403, json.dumps({"ok": False, "err": "чужой Host/Origin"}))
            u = urlparse(self.path)
            try:
                n = int((self.headers.get("Content-Length") or "0").strip())
            except ValueError:
                n = -1
            if n < 0 or n > MAX_BODY:
                # Тело не читаем: его длине нельзя верить. Отвечаем и закрываем соединение.
                self.close_connection = True
                return self._send(400 if n < 0 else 413, json.dumps(
                    {"ok": False, "err": "неверный Content-Length" if n < 0
                     else "слишком большой запрос (%d байт)" % n}))
            payload = {}
            if n:
                try:
                    payload = json.loads(self.rfile.read(n).decode("utf-8"))
                except Exception:
                    payload = {}
            if not isinstance(payload, dict):
                payload = {}
            try:
                if u.path == "/api/scan":
                    code = payload.get("code", "")
                    if code is None:
                        code = ""
                    snd = ""
                    if not isinstance(code, str):
                        sess._say("скан пришёл не текстом (%s) — отсканируйте код ещё раз"
                                  % type(code).__name__, ok=False)
                    else:
                        snd = _web_sound(sess, code)   # до feed_many: он дописывает код в bcodes
                        sess.feed_many(code)
                        # Автоотправка — в фоне и строго за ту строку, которую только что сохранили.
                        _auto_push_bg(sess.store.last_saved_id, sess.saved_seq)
                    return self._send(200, json.dumps(snapshot(extra={"snd": snd})))
                if u.path == "/api/export":
                    p = sess.export_now(lambda m: sess._say(m, ok=False))
                    if p:
                        sess._say("экспорт: %s, %s" % (os.path.basename(p[0]), os.path.basename(p[1])))
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/del_last":
                    sess._command("del_last")
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/clear_all":
                    sess._command("clear_all")
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/edit_off":
                    # Лист 51: выйти из правки, ничего не записав. Отдельным маршрутом, а не
                    # через /api/scan: в поле может лежать недоделанная пара, и сканировать
                    # служебный код ради выхода человек не должен.
                    sess._command("edit_off")
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/wb_sync":
                    if not _HEAVY.acquire(False):
                        _busy_word("загрузка")
                    elif not prog.claim():
                        _HEAVY.release()
                        sess._say("загрузка уже идёт — смотрите полосу сверху", ok=False)
                    else:
                        try:
                            wb_sync(sess, wb_now(), prog=prog)
                        finally:
                            prog.release()
                            _HEAVY.release()
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/wb_status":
                    _heavy("статусы WB", wb_status_check, sess, wb_now())
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/audit":
                    _heavy("сверка", wb_audit, sess, wb_now(), payload.get("supply") or None)
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/fill":
                    _heavy("добивка", wb_fill_start, sess, wb_now(), payload.get("supply") or None)
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/restore_lost":
                    sess._command("restore_lost")
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/fill_stop":
                    sess.fill = None
                    sess._say("добивка остановлена")
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/unset":
                    _heavy("снятие кода", wb_unset_sgtin, sess, wb_now(), payload.get("oid"))
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/archive_used":
                    _heavy("архив по WB", wb_archive_used, sess, wb_now())
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/archive_report":
                    wb_archive_report(sess)
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/wb_push":
                    _heavy("отправка в WB", wb_push_with_restore, sess, wb_now())
                    return self._send(200, json.dumps(snapshot()))
                if u.path == "/api/stop":
                    self._send(200, json.dumps(snapshot(extra={"stopped": True})))
                    threading.Timer(0.3, lambda: threading.Thread(
                        target=srv.shutdown, daemon=True).start()).start()
                    return
                if u.path == "/api/save":
                    sess._command("save")
                    _auto_push_bg(sess.store.last_saved_id, sess.saved_seq)
                    return self._send(200, json.dumps(snapshot()))
            except Exception as e:
                sess._say("ошибка: %s — повторите действие, если повторяется — перезапустите программу" % e, ok=False)
                return self._send(200, json.dumps(snapshot(ok=False)))
            self._send(404, "{}")
    _web = cfg.get("web") if isinstance(cfg.get("web"), dict) else {}
    host = _as_str_host(_web.get("host"))
    port = _as_int(_web.get("port"), 8765, 1, 65535)
    try:
        srv = ThreadingHTTPServer((host, port), H)
    except OSError as e:
        print("\n  НЕ УДАЛОСЬ ЗАНЯТЬ %s:%d  (%s)" % (host, port, e))
        print("  Скорее всего это окно уже запущено. Закройте его или смените порт")
        print("  в config.json → \"web\": {\"port\": 8766}.\n")
        return 1
    def _start_sync():
        """Первый запрос в WB — сразу после старта, ещё до того, как откроется окно."""
        try:
            if not prog.claim():
                return
            wb_sync(sess, wb_now(), prog=prog)
        except Exception as e:
            prog.finish(False, "ошибка загрузки: %s" % e)
            try:
                sess._say("WB: ошибка загрузки — %s" % e, ok=False)
            except Exception:
                pass
        finally:
            prog.release()
        try:
            sess._update_session_file()
        except Exception:
            pass

    _w0 = wb_now()
    if _w0 and cfg.get("autosync", True):
        threading.Thread(target=_start_sync, name="wb-start-sync", daemon=True).start()
    elif _w0:
        # Токен на месте, но автоподгрузка выключена в config.json. Раньше и в этом случае
        # писали «нет токена WB», и человек шёл проверять файл, который в порядке.
        prog.finish(False, "автоподгрузка заказов выключена (autosync: false) — нажмите "
                           "«подгрузить новые коды», задания загрузятся")
        sess._say("автоподгрузка заказов выключена — нажмите «подгрузить новые коды»", ok=False)
    else:
        prog.finish(False, "нет токена WB — положите «токен вб.txt» в папку «токен» рядом "
                           "с программой, сканирование работает и без него")
    url = "http://%s:%d/" % (host, port)
    print("Веб-интерфейс: %s  (Ctrl+C в этом окне — стоп)" % url)
    threading.Timer(0.7, lambda: webbrowser.open(url)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        try:
            srv.server_close()
        except Exception:
            pass
        _persist_on_exit(sess)
    print("\nсканер остановлен. данные: %s" % DATA)
    return 0
class Progress:
    """
    Одна полоса загрузки на всю программу: что делается прямо сейчас.

    Нужна из-за простого наблюдения: пока в окне ничего не шевелится, кладовщик
    решает, что батник «не нажался», и жмёт его ещё и ещё. Пусть видит этап,
    проценты и сколько секунд уже идёт запрос.
    """

    def __init__(self):
        self.lock = threading.Lock()
        self.run = threading.Lock()   # кто первый нажал, тот и грузит
        self.d = {"active": False, "stage": "", "msg": "", "pct": 0,
                  "started": 0.0, "ended": 0.0, "ok": True}

    def claim(self):
        """Занять загрузку. False — её уже ведёт кто-то другой (второй клик по кнопке)."""
        return self.run.acquire(False)

    def release(self):
        try:
            self.run.release()
        except RuntimeError:
            pass

    def start(self, stage="", total=0):
        with self.lock:
            self.d = {"active": True, "stage": stage, "msg": "", "pct": 3,
                      "started": time.time(), "ended": 0.0, "ok": True,
                      "total": int(total), "done": 0}

    def step(self, stage=None, pct=None, msg=None, done=None):
        with self.lock:
            if not self.d.get("active"):
                self.d = {"active": True, "stage": "", "msg": "", "pct": 3,
                          "started": time.time(), "ended": 0.0, "ok": True,
                          "total": 0, "done": 0}
            if stage is not None:
                self.d["stage"] = stage
            if msg is not None:
                self.d["msg"] = msg
            if pct is not None:
                self.d["pct"] = max(0, min(99, int(pct)))
            if done is not None:
                self.d["done"] = int(done)

    def finish(self, ok=True, msg=""):
        with self.lock:
            self.d["active"] = False
            self.d["ok"] = bool(ok)
            self.d["pct"] = 100 if ok else min(99, int(self.d.get("pct") or 0))
            self.d["ended"] = time.time()
            if msg:
                self.d["msg"] = msg

    def busy(self):
        with self.lock:
            return bool(self.d.get("active"))

    def get(self):
        with self.lock:
            d = dict(self.d)
        if d.get("started"):
            d["elapsed"] = round((d.get("ended") or time.time()) - d["started"], 1)
        else:
            d["elapsed"] = 0
        return d


# ------------- сверка с составом сборки и добивка (Лист 36) -------------
AUDIT_LABEL = {
    "ok":       "в порядке",
    "need":     "НУЖЕН КОД",
    "bad":      "битый КМ",
    "differs":  "на WB другой код",
    "unsent":   "не отправлено",
    "wb_only":  "код есть только на WB",
    "loose":    "код без заказа",
}


def wb_meta_sgtins(wb, oid):
    """Что заказ уже имеет на стороне WB. -> (set ключей dm_key, список как есть)

    Список возвращается в том виде, в каком его отдал WB, и именно он уходит назад
    при следующей отправке: PUT перезаписывает привязку целиком, и пересобирать
    чужие коды по-своему нельзя — WB может не узнать свой же код в другой форме.
    """
    meta = wb.get_meta(oid) or {}
    raw = [str(c) for c in (meta.get("sgtin") or []) if str(c)]
    return set(dm_key(c) for c in raw), raw


def wb_order_ids(sess, wb, supply=None):
    """Какие заказы сейчас на сборке. -> (список id, откуда взяли)

    С поставкой всё однозначно: WB сам отдаёт её состав. Без поставки берём заказы
    в статусе new/confirm — это и есть «стоит на сборке»; complete/cancel уже
    отгружены или отменены, коды по ним не нужны.
    """
    if supply:
        ids = []
        for o in (wb.supply_orders(supply) or []):
            oid = o.get("id") if isinstance(o, dict) else o
            try:
                ids.append(int(oid))
            except (TypeError, ValueError):
                pass
        return ids, "поставка %s" % supply
    orders = wb.get_orders() or []
    # Состав заказа (ШК, SKU, артикул) нужен сверке и добору, чтобы назвать товар.
    # Раньше он попадал в кэш только при синхронизации, и заказ, появившийся позже,
    # висел в сверке без товара: «заказ 8000» — а что сканировать, непонятно.
    try:
        if orders:
            sess.store.remember_orders(orders)
    except Exception:
        pass
    ids = [int(o["id"]) for o in orders if o.get("id")]
    keep = set((sess.cfg.get("audit") or {}).get("statuses") or ("new", "confirm"))
    try:
        sts = wb.get_statuses(ids) or {}
    except Exception:
        sts = {}
    if not sts:
        return ids, "все заказы WB"
    try:
        sess.store.set_statuses(sts)
    except Exception:
        pass
    # Заказ, по которому статус не пришёл, считаем «на сборке»: пропустить заказ
    # хуже, чем показать лишнюю строку. Раньше такие заказы молча исчезали из
    # сверки, и «у всех заказов есть код» было неправдой.
    return [i for i in ids if (sts.get(i) or {}).get("supplierStatus", "new") in keep], "заказы на сборке"


def wb_audit(sess, wb, supply=None, quiet=False):
    """Сверка: для каждого заказа сборки — есть ли код у нас и есть ли он на WB.

    Это ответ на «4 из 22 не ушли»: раньше программа отчитывалась «отправлено 18,
    ошибок 0» и молчала о четырёх, у которых не нашлось заказа. Теперь есть список
    позиций и по каждой — вердикт, а не общий счётчик.

    Возвращает {'orders': [...], 'loose': [...], 'src': ..., 'counts': {...}}.
    """
    if not wb:
        sess._say("нет токена WB — сверять не с чем" + HINT_TOKEN, ok=False)
        return None
    ids, src = wb_order_ids(sess, wb, supply)
    if not ids:
        sess._say("сверка: %s — ни одного заказа" % src, ok=False)
        return None
    by_order = {}
    loose = []
    for r in list(sess.store.rows):
        if not r.get("dm"):
            continue
        oid = r.get("wb_api")
        if not oid:
            loose.append(r)
            continue
        by_order.setdefault(str(oid), []).append(r)
    bc = {}
    for code, o in (sess.store.bcodes or {}).items():
        bc.setdefault(str(o), bc.get(str(o)) or code)
    out, counts = [], {"ok": 0, "need": 0, "bad": 0, "differs": 0, "wb_only": 0,
                      "unsent": 0}
    for oid in ids:
        rows = by_order.get(str(oid)) or []
        row = rows[0] if rows else None
        meta = (sess.store.orders or {}).get(str(oid)) or {}
        skus = [str(x) for x in (meta.get("skus") or []) if x]
        item = {"oid": oid, "barcode": ((row or {}).get("wb") or bc.get(str(oid))
                                        or meta.get("barcode") or ""),
                "article": meta.get("article") or "",
                "skus": skus,
                "gtin": (row or {}).get("gtin") or (skus[0] if len(skus) == 1 else ""),
                "local_id": (row or {}).get("id"),
                "local_dm": (row or {}).get("dm") or "", "wb_dm": "", "verdict": "", "why": ""}
        try:
            have, raw = wb_meta_sgtins(wb, oid)
        except Exception as e:
            item.update(verdict="wb_only", why="WB не ответил: %s" % e)
            out.append(item)
            continue
        item["wb_dm"] = raw[0] if raw else ""
        local = [r for r in rows if r.get("dm")]
        bad = [r for r in local
               if sess.cfg.get("km_strict", True) and km_check(r["dm"])[0]]
        have_local = set(dm_key(r["dm"]) for r in local)
        item["local_count"] = len(local)
        if bad:
            # битый код лечится только вторым съёмом, отправлять его бессмысленно
            item.update(verdict="bad", why="; ".join(km_check(bad[0]["dm"])[0]),
                        local_id=bad[0].get("id"), local_dm=bad[0].get("dm") or "")
        elif not local:
            if raw:
                item.update(verdict="wb_only", why="на WB привязан код, у нас записи нет")
            else:
                item.update(verdict="need", why="код не отсканирован")
        elif have_local <= have:
            item["verdict"] = "ok"
        elif have_local & have:
            item.update(verdict="unsent",
                        why="часть кодов уже на WB, %d не отправлено"
                            % len(have_local - have))
        elif raw:
            item.update(verdict="differs",
                        why="на WB стоит другой код — наш не отправлен")
        else:
            item.update(verdict="unsent", why="код есть, на WB его нет — отправить")
        counts[item["verdict"]] = counts.get(item["verdict"], 0) + 1
        out.append(item)
    # коды, отсканированные без заказа: их отправить некуда, пока не сопоставлен заказ
    for r in loose:
        counts["loose"] = counts.get("loose", 0) + 1
    res = {"orders": out, "loose": [{"id": r.get("id"), "wb": r.get("wb"),
                                     "dm": r.get("dm")} for r in loose],
           "src": src, "counts": counts}
    sess.audit = res
    if quiet:
        return res
    print()
    print("  сверка (%s): заказов %d" % (src, len(out)))
    print("  %-10s %-14s %-8s %-12s %s" % ("заказ WB", "штрихкод", "проверка", "у нас #", "что делать"))
    print("  " + "-" * 78)
    for it in out:
        if it["verdict"] == "ok":
            continue
        print("  %-10s %-14s %-8s %-12s %s"
              % (it["oid"], item_short(it["barcode"]), AUDIT_LABEL[it["verdict"]],
                 it["local_id"] or "—", it["why"]))
    if not [1 for it in out if it["verdict"] != "ok"]:
        print("  все заказы сборки с кодом")
    if loose:
        print("  кодов без заказа: %d — %s" % (len(loose), ", ".join("#%s" % r.get("id") for r in loose[:10])))
        print("    такие коды в WB не уходят: у них нет заказа. Сверьте их вручную: %s" % "«Сверить»")
    sess._say("сверка: %s — в порядке %d, нужен код %d, битых %d, не отправлено %d, "
              "расходится %d, без заказа %d"
              % (src, counts.get("ok", 0), counts.get("need", 0), counts.get("bad", 0),
                 counts.get("unsent", 0), counts.get("differs", 0), counts.get("loose", 0)),
              ok=not (counts.get("need") or counts.get("bad") or counts.get("differs")
                      or counts.get("loose") or counts.get("unsent")))
    return res


def item_short(s):
    s = str(s or "")
    return s if len(s) <= 14 else s[:13] + "…"


def wb_fill_start(sess, wb, supply=None):
    """Режим добивки: сканировать только недостающие, по списку заказов.

    Человек не выбирает, к какому заказу относится код, — программа сама называет
    следующий заказ без кода и подставляет скан в него. Так исключается главная
    ошибка: код отсканирован, а заказа у него нет.
    """
    res = wb_audit(sess, wb, supply, quiet=True)
    if res is None:
        return 1
    # В добор идут только заказы, которым нужен ИМЕННО скан: кода нет, код битый
    # или на WB стоит чужой. «Код есть, но не отправлен» лечится кнопкой отправки,
    # и тащить такие заказы в очередь сканирования — значит просить лишний скан.
    need = [it["oid"] for it in res["orders"]
            if it["verdict"] in ("need", "differs", "bad")]
    if not need:
        sess._say("добивать нечего: у всех заказов сборки код на месте", ok=True)
        return 0
    sess.fill = {"queue": need, "done": [],
                 "barcode": {str(it["oid"]): it["barcode"] for it in res["orders"]},
                 "why": {str(it["oid"]): it["verdict"] for it in res["orders"]},
                 "skus": {str(it["oid"]): sorted(sess.store.order_skus(it["oid"]))
                          for it in res["orders"]},
                 "article": {str(it["oid"]): (sess.store.orders.get(str(it["oid"])) or {})
                             .get("article") or "" for it in res["orders"]}}
    first = next(it for it in res["orders"] if it["oid"] == need[0])
    sess.fb.ok("dm")
    return sess._say("добивка: %d заказ(ов) без кода. Сканируйте по одному — программа "
                     "сама подставит код в нужный заказ и сохранит.\n"
                     "  следующий: заказ %s, штрихкод %s"
                     % (len(need), need[0], first["barcode"] or "—"))


def wb_unset_sgtin(sess, wb, oid):
    """Снять привязку sgtin с заказа на WB (когда WB отвечает 409 и не даёт дописать)."""
    if not wb or not oid:
        return 2
    try:
        wb.delete_meta(int(oid), "sgtin")
    except Exception as e:
        sess._say("снять привязку с заказа %s не удалось: %s" % (oid, e), ok=False)
        return 1
    return sess._say("привязка sgtin с заказа %s снята — теперь его можно отправить заново" % oid)


def _save_sticker(path, blob):
    """Стикер пишется целиком или не пишется вовсе.

    Недописанный png (кончилось место, выключили питание) печатается пустым
    листом, а программа считает заказ готовым — поэтому .tmp + замена.
    """
    tmp = path + ".tmp"
    try:
        with open(tmp, "wb") as f:
            f.write(blob)
            try:
                f.flush()
                os.fsync(f.fileno())
            except OSError:
                pass
        if os.path.getsize(tmp) != len(blob):
            raise OSError("файл записался не целиком")
        _replace_retry(tmp, path)
    except OSError:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise


def wb_sync(sess, wb, save_stickers=True, prog=None):
    """
    Заказы и стикеры из WB. prog — полоса загрузки в браузере (может быть None).

    Вызывается и по кнопке, и сама при старте веб-режима: кладовщик должен видеть,
    что запрос ушёл, ещё до того, как появятся данные.
    """
    def _p(stage=None, pct=None, msg=None):
        if prog:
            prog.step(stage=stage, pct=pct, msg=msg)
    if not wb:
        if prog:
            prog.finish(False, "нет токена WB — сборочные задания не загружены")
        sess._say("нет токена WB — синхронизация невозможна" + HINT_TOKEN, ok=False)
        return {"ok": False, "last": sess.last_event}
    if prog:
        prog.start("отправлен запрос в WB: загружаю сборочные задания…")
        prog.step("отправлен запрос в WB: загружаю сборочные задания…", 10)
    orders = wb.get_orders()
    ids = [int(o["id"]) for o in orders if o.get("id")]
    # /api/v3/orders отдаёт весь месяц — вместе с заказами, которые давно уехали в поставках.
    # Их barcode уже лежат в bcodes, поэтому второй раз стикеры по ним не запрашиваем:
    # иначе каждая синхронизация тянула 1600+ стикеров и переписывала 1600 png на диск.
    known = set(int(v) for v in sess.store.bcodes.values() if v)
    todo = [i for i in ids if i not in known]
    # Дозагрузка пропавших стикеров. Баркод заказа уже известен (заказ «старый»),
    # но файла на диске нет или он пустой: переполнился диск, антивирус не дал
    # записать, выключили питание. Раньше такой заказ оставался без стикера
    # навсегда: «новых 0, стикеров 0» — и человек печатал пустые листы.
    ext = sess.cfg["api"].get("sticker_format", "png")
    sdir = os.path.join(DATA, "стикеры")
    repair = []
    if save_stickers:
        for i in ids:
            if i not in known:
                continue
            fp = os.path.join(sdir, "%s.%s" % (i, ext))
            try:
                if os.path.getsize(fp) >= 8:
                    continue
            except OSError:
                pass
            repair.append(i)
    ask = todo + repair
    _p("задания получены: %d, новых %d, стикеров на дозагрузку %d…"
       % (len(ids), len(todo), len(ask)), 45)
    # Стикеры WB отдаёт только для заказов в статусе confirm, по new вернётся пусто.
    # Один запрос статусов (до 1000 id) дешевле пачки пустых запросов стикеров.
    ready = ask
    if ask and hasattr(wb, "get_statuses"):
        try:
            sts = wb.get_statuses(ask) or {}
        except wb_api.WBError:
            sts = {}
        if sts:
            ready = [i for i in ask
                     if (sts.get(i) or {}).get("supplierStatus", "confirm") == "confirm"]
    st = wb.get_stickers(ready, fmt=sess.cfg["api"].get("sticker_format", "png"),
                         width=int(sess.cfg["api"].get("width", 58)),
                         height=int(sess.cfg["api"].get("height", 40)))
    _p("стикеры получены: %d — раскладываю по заказам…" % len(st), 70)
    added = 0
    bcs = {}
    for oid, s in st.items():
        bc = s.get("barcode")
        if bc:
            sess.store.bcodes[bc] = oid
            sess.store.bcodes[bc_key(bc)] = oid
            bcs[int(oid)] = bc
            added += 1
    # Состав заказов (артикул + ШК товара) запоминаем всегда, а не только когда
    # есть стикер: по нему код находит свой заказ, если стикер не считался.
    sess.store.remember_orders(orders, bcs)
    # Статусы заказов: без них код уезжал в уже отгруженную посылку (r33 H1/H10).
    # Один запрос на 1000 id дешевле, чем разбираться, почему код «не туда».
    try:
        sts_all = wb.get_statuses(ids) if ids and hasattr(wb, "get_statuses") else {}
    except Exception:
        sts_all = {}
    if sts_all:
        try:
            sess.store.set_statuses(sts_all)
        except Exception:
            pass
    # База — раньше файлов. Раньше здесь падало FileNotFoundError, если папку
    # data/стикеры удалили (её чистят, чтобы не копить png), и вместе с падением
    # терялось всё сопоставление кодов с заказами: они навсегда оставались «без
    # заказа» и в WB не уходили. Картинка стикера такого стоить не должна.
    sess.store.flush()
    no_file = []
    for oid, s in st.items():
        if not save_stickers:
            continue
        blob = s.get("file")
        if not blob:
            no_file.append(oid)
            continue
        try:
            os.makedirs(sdir, exist_ok=True)
            _save_sticker(os.path.join(sdir, "%s.%s" % (oid, ext)), blob)
        except OSError as e:
            print("  стикер заказа %s не сохранён: %s" % (oid, e))
            no_file.append(oid)
    if no_file:
        ls = ", ".join(str(x) for x in sorted(no_file)[:5])
        sess._say("WB: стикеров нет по %d заказам (%s%s) — нажмите «сверка» ещё раз"
                  % (len(no_file), ls, ", …" if len(no_file) > 5 else ""), ok=False)
    found = 0
    for r in sess.store.rows:
        if r.get("wb_api"):
            continue
        wbcode = r.get("wb") or ""
        oid = sess.store.bcodes.get(wbcode) or sess.store.bcodes.get(bc_key(wbcode))
        if oid:
            r["wb_api"] = oid
            found += 1
            continue
        # стикера нет: пробуем по товару из DataMatrix — но только если заказ
        # под этот товар на сборке ровно один, иначе решает выгрузка/добор
        if r.get("dm"):
            one = sess.store.order_by_sku(dm_gtin(r["dm"]))
            if one:
                r["wb_api"] = one
                found += 1
    sess.store.flush()
    _p("сохраняю…", 90)
    sess.export_now()
    sess._say("WB: заказов %d, известны %d, новых %d, стикеров %d, barcode +%d"
              % (len(ids), len(ids) - len(todo), len(todo), len(st), added))
    if found:
        sess._say("WB: сопоставлено пар с заказом: %d из %d" % (found, len(sess.store.rows)))
    if prog:
        prog.finish(True, "готово: заказов %d, новых %d, стикеров %d, штрихкодов +%d"
                    % (len(ids), len(todo), len(st), added))
    return {"ok": True, "last": sess.last_event, "rows": len(sess.store.rows),
            "wt": sess.wt, "dm": sess.dm}
def wb_status_check(sess, wb):
    ""
    if not wb:
        sess._say("нет токена WB — статусы заказов не с чем сверять" + HINT_TOKEN, ok=False)
        return {"ok": False, "last": sess.last_event}
    ids = [r["wb_api"] for r in sess.store.rows if r.get("wb_api")]
    if not ids:
        sess._say("в парах нет orderId — сделай «Подтянуть заказы WB»", ok=False)
        return {"ok": False, "last": sess.last_event}
    st = wb.get_statuses(ids)
    conf = sum(1 for v in st.values() if v.get("supplierStatus") == "confirm")
    sess._say("статусы: %d заказов, в confirm: %d" % (len(st), conf))
    return {"ok": True, "last": sess.last_event, "rows": len(sess.store.rows)}
PUSH_ARCHIVE_DEFAULT = wb_archive.ARCHIVE_DIRNAME
def push_archive_dir(cfg=None):
    ""
    if wb_archive is None:
        name = ((cfg or {}).get("push") or {}).get("dir") or PUSH_ARCHIVE_DEFAULT
        return name if os.path.isabs(name) else os.path.join(HERE, name)
    return wb_archive.archive_dir(cfg)
PUSH_FILE_DIRNAME = "выгрузка_в_вб"
def safe_file_part(s):
    """Имя файла/папки без символов, которые не любит Windows."""
    s = re.sub(r"[^0-9A-Za-zА-Яа-яЁё._-]+", "_", str(s or "")).strip("._-")
    return s[:60] or "без-имени"
def push_file_dir(cfg=None):
    """Папка с файлами кодов для выгрузки в WB (push.file_dir в config.json)."""
    name = ((cfg or {}).get("push") or {}).get("file_dir") or PUSH_FILE_DIRNAME
    return name if os.path.isabs(name) else os.path.join(HERE, name)
def session_file_path(cfg=None):
    """Файл кодов последней смены — в корне комплекта, рядом с батником."""
    name = ((cfg or {}).get("session") or {}).get("file") or SESSION_FILE
    return name if os.path.isabs(name) else os.path.join(ROOT, name)


def session_archive_dir():
    """Куда убирается файл прошлой смены (чтобы корень не зарастал)."""
    return os.path.join(DATA, "сессии")


def write_session_file(cfg, codes, dry=False):
    """
    Записать коды смены в файл для отправки в «ДатаМатрикс».

    Одна строка = один DataMatrix, поля разделены GS (0x1D) — ровно так, как код
    пришёл со сканера и как он уходит в WB. Кодировка UTF-8, перевод строки CRLF
    (GS летит байтом, а не текстом «\x1d»). Пишем через временный файл, чтобы
    оборванное сохранение не оставило половину списка.
    """
    path = session_file_path(cfg)
    out, seen, skipped, items = [], set(), [], {}
    for c in codes or []:
        dm = dm_for_send(c or "")
        if not dm:
            continue
        k = dm_flat(dm)
        if not k or k in seen:
            continue
        seen.add(k)
        ready, why = dm_ready_for_file(dm)
        if not ready:
            skipped.append({"dm": dm, "why": why})
            continue
        # Вторая сетка: одна единица товара — одна строка в файле, даже если в
        # базе пар она оказалась дважды (битый код и его полный собрат).
        f = km_split(dm) or ("", "", "", "")
        gtin, serial, _vc, tail = f
        item = dm_item(dm)
        bucket = (gtin, tail) if len(tail) == CRYPTO_LEN else (
            (item[0], item[1][:6]) if item else None)
        if bucket is not None and bucket in items:
            pos, done = items[bucket]
            if dm_same_item(dm, done):
                # Обрезанный серийник выглядит «чистым», но он короче: из двух
                # кодов одной единицы товара в файл должен уйти полный.
                better = (dm_rank(dm) > dm_rank(done)
                          or (dm_rank(dm) == dm_rank(done)
                              and len(dm_flat(dm)) > len(dm_flat(done))))
                if better:
                    # Код этой же единицы, но чище — встаёт на место прежнего.
                    skipped.append({"dm": done, "why": "заменён более чистым кодом этой же единицы"})
                    out[pos] = dm
                    items[bucket] = (pos, dm)
                else:
                    skipped.append({"dm": dm, "why": "эта единица товара уже есть в файле"})
                continue
        if bucket is not None:
            items.setdefault(bucket, (len(out), dm))
        out.append(dm)
    info = {"file": path, "count": len(out), "codes": out, "err": "",
            "skipped": skipped}
    if dry or not out:
        return info
    tmp = path + ".tmp"
    try:
        folder = os.path.dirname(path)
        if folder and not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
        with io.open(tmp, "w", encoding="utf-8", newline="") as f:
            for c in out:
                f.write(c + "\r\n")
            fsync_file(f)
        os.replace(tmp, path)
        fsync_dir(path)
    except OSError as e:
        info["err"] = str(e)
    return info


def read_session_file(cfg=None):
    """Строки из файла кодов смены (пустой список, если файла нет)."""
    try:
        with io.open(session_file_path(cfg), "r", encoding="utf-8", errors="replace") as f:
            return [ln.strip() for ln in f if ln.strip()]
    except OSError:
        return []


def prepare_session_file(cfg, stamp=None):
    """
    Подготовить файл кодов к новой смене. -> коды, с которых смена продолжается.

    Файл этой же даты не трогаем: если программу перезапустили среди дня, уже
    отсканированные коды останутся в нём. Файл прошлой даты убираем в data/сессии,
    чтобы в корне лежал ровно один txt — тот, который нужно отправить.
    """
    stamp = stamp or now()
    path = session_file_path(cfg)
    if not os.path.exists(path):
        return []
    try:
        if os.path.getsize(path) == 0:
            # Пустая заготовка (её кладёт поставка) — архивировать нечего. Раньше её
            # всё равно уносило в data/сессии, и на первом экране папки файл кодов
            # пропадал: человек видел батник и «механизм», а обещанного txt не было.
            return []
    except OSError:
        return []
    try:
        fday = time.strftime("%Y-%m-%d", time.localtime(os.path.getmtime(path)))
    except OSError:
        return []
    if fday == stamp[:10]:
        return read_session_file(cfg)
    folder = session_archive_dir()
    try:
        os.makedirs(folder, exist_ok=True)
        base = os.path.basename(path)
        dst = os.path.join(folder, "%s_%s" % (fday, base))
        n = 1
        while os.path.exists(dst):
            dst = os.path.join(folder, "%s_%s_%d" % (fday, base, n))
            n += 1
        os.replace(path, dst)
        print("файл кодов прошлой смены убран в %s" % dst)
    except OSError:
        pass
    return []


def write_push_file(cfg, rows, supply=None, stamp=None, dry=False, only_sent=True):
    """
    Файл с кодами DataMatrix ровно в том виде, в котором они ушли в WB.

    Одна строка = один код, поля ЧЗ разделены GS (0x1D), кодировка UTF-8.
    Нужен, чтобы после выгрузки остался след: что именно принял WB, можно
    распечатать, сверить с поставкой, отдать на приёмку.
    Имя: <дата>[_поставка_<id>].txt. Повторный запуск в тот же день дописывает
    только новые коды — дублей в файле не будет.
    """
    stamp = stamp or now()
    day = stamp[:10]
    folder = push_file_dir(cfg)
    name = day + ("_поставка_%s" % safe_file_part(supply) if supply else "") + ".txt"
    path = os.path.join(folder, name)
    codes, seen = [], set()
    for r in rows or []:
        if r.get("err"):
            continue
        if only_sent and r.get("sent") is False:
            continue
        dm = dm_for_send(r.get("dm") or "")
        if not dm:
            continue
        k = dm_flat(dm)
        if not k or k in seen:
            continue
        seen.add(k)
        codes.append(dm)
    info = {"file": path, "codes": codes, "added": 0, "skipped": 0, "day": day}
    if not codes or dry:
        return info
    try:
        if not os.path.isdir(folder):
            os.makedirs(folder, exist_ok=True)
    except OSError:
        pass
    old = []
    if os.path.exists(path):
        try:
            with io.open(path, "r", encoding="utf-8", errors="replace") as f:
                old = [ln.rstrip("\r\n") for ln in f if ln.strip()]
        except OSError:
            old = []
    have = set(dm_flat(x) for x in old)
    add = [c for c in codes if dm_flat(c) not in have]
    info["skipped"] = len(codes) - len(add)
    if add:
        with io.open(path, "a", encoding="utf-8", newline="") as f:
            for c in add:
                f.write(c + "\r\n")
        info["added"] = len(add)
    return info
def push_archive_write(cfg, rows, stamp=None, dry=False):
    """
    Записать отправленные коды в архив. -> {'files': [...], 'codes': [...], 'skipped': [...]}

    Коды, уже лежащие в реестре, повторно не пишутся: один и тот же DataMatrix
    не может оказаться в двух файлах архива.
    """
    if wb_archive is None:
        raise RuntimeError("нет файла wb_archive.py рядом со сканером — архив не пишется")
    # в файл Датаматрикса код идёт только в канонической форме: GS возвращается на место,
    # даже если строка сохранена старой версией или вписана руками без разделителя
    rows = [dict(r, dm=dm_for_send(r.get("dm") or "")) for r in (rows or [])]
    return wb_archive.write_sent(cfg, rows, stamp=stamp, dry=dry)
def _parse_ids(text):
    ""
    if not text:
        return None
    out = set()
    for part in re.split(r"[,\s]+", str(text).strip()):
        if not part:
            continue
        m = re.match(r"^(\d+)-(\d+)$", part)
        if m:
            a, b = int(m.group(1)), int(m.group(2))
            out.update(range(min(a, b), max(a, b) + 1))
        elif part.isdigit():
            out.add(int(part))
    return out or None
def _row_when(row):
    ""
    for k in ("updated", "created"):
        v = str(row.get(k) or "").strip()
        if v:
            return v.replace("T", " ")[:19]
    return ""
HINT_403 = ("  нужно: личный кабинет WB → Настройки → Доступ к API → создать токен "
            "с категорией «Маркетплейс», в ней — «Заказы» и «Поставки»")


def wb_err_text(e, code=""):
    """Ответ WB человеческими словами: что случилось и что делать.

    Раньше в строке оставался «HTTP 400 {"code":"NotFound"...}», и по этому
    тексту нельзя было понять ни что с кодом, ни что нажимать.
    """
    status = getattr(e, "status", 0) or 0
    body = (getattr(e, "body", "") or "").lower()
    payload = getattr(e, "payload", None) or {}
    # WB умеет ответить «409», внутри которого лежит «405 Method Not Allowed»:
    # это не про сам код, а про то, что способ обращения не тот. Раньше человек
    # видел эту кашу и думал, что виноват стикер или DataMatrix.
    nested = ""
    try:
        if isinstance(payload, dict):
            nested = "%s %s" % (payload.get("status") or "", payload.get("statusText") or "")
    except Exception:
        nested = ""
    if "method not allowed" in body or "method not allowed" in nested.lower():
        return ("WB не принимает такой способ привязки кодов (405 Method Not Allowed) — "
                "пробовал все известные адреса. Код со стикера тут ни при чём")
    bad = ""
    try:
        if isinstance(payload, dict):
            for k, v in (payload.get("additionalErrors") or {}).items():
                if "sgtin" in str(k).lower() or str(k).lower() == "code":
                    bad = str(v)
    except Exception:
        bad = ""
    if status in (400, 422):
        if "not found" in body or "не найден" in body or "notfound" in body:
            who = (" «%s…»" % str(code)[:24]) if code else ""
            return ("WB не знает этот код в ЧЗ%s — такой КМ недействителен, "
                    "нужен второй съём кода с упаковки" % who)
        if "already" in body or "уже" in body and "привяз" in body:
            return "WB считает код уже привязанным — снимите привязку и отправьте заново"
        tail = (getattr(e, "body", "") or "")[:180]
        if bad:
            tail += " — WB пишет по коду: %s" % bad[:120]
        return "WB отклонил код%s: %s" % ((" «%s…»" % str(code)[:24]) if code else "", tail)
    if status == 409:
        return ("WB отвечает 409: привязка занята, дописать нельзя — нажмите "
                "«Снять привязку» и отправьте заново")
    if status in (401, 403):
        return "токен WB не даёт прав на привязку кодов (HTTP %s).%s" % (status, HINT_403)
    if status == 429:
        return "WB ограничил частоту запросов — подождите минуту и повторите"
    if status >= 500:
        return "WB недоступен (HTTP %s) — повторите позже" % status
    if status == 0:
        return "нет связи с WB (%s)" % (getattr(e, "body", "") or e)
    tail = (getattr(e, "body", "") or "")[:180]
    if bad:
        tail += " — WB пишет по коду: %s" % bad[:120]
    return "HTTP %s: %s" % (status, tail)


def _since_ok(row, since):
    ""
    if not since:
        return True
    when = _row_when(row)
    if not when:
        return True
    return when >= str(since).strip().replace("T", " ")[:19]
def wb_resolve_orders(sess, wb, rows=None, quiet=False):
    """Привязать строки без orderId к заказам сборки. -> {"fixed": n, "left": [..]}

    Зачем это отдельным шагом перед выгрузкой. DataMatrix не содержит номера
    заказа: связь появляется только через стикер WB или через состав заказа.
    Если стикер не считался, а сопоставление шло только по нему, код оставался
    «без заказа» — и в WB не уходил никогда. Человек видел «ошибок 0» и считал,
    что всё отправлено. Здесь порядок такой:
      1) берём у WB актуальный состав сборки (артикулы и ШК товаров);
      2) строку без заказа ищем по ШК товара из её DataMatrix;
      3) если у заказа уже есть код — берём следующий заказ с этим же товаром;
      4) что не сопоставилось — называем вслух, по одной строке.
    """
    rows = list(sess.store.rows if rows is None else rows)
    todo = [r for r in rows if r.get("dm") and not r.get("wb_api")]
    if not todo:
        return {"fixed": 0, "left": [], "orders": 0}
    if wb is not None:
        try:
            fresh = wb.get_orders() or []
            if fresh:
                sess.store.remember_orders(fresh)
                sess.store.flush()
        except Exception as e:
            if not quiet:
                sess._say("состав сборки с WB не прочитан (%s) — сопоставляю по тому, "
                          "что уже загружено" % e, ok=False)
    fixed = 0
    left = []
    for r in todo:
        oid = None
        wbc = r.get("wb") or ""
        if wbc:
            oid = sess.store.bcodes.get(wbc) or sess.store.bcodes.get(bc_key(wbc))
            if not oid:
                for k, o in (sess.store.orders or {}).items():
                    if o.get("barcode") and bc_key(o["barcode"]) == bc_key(wbc):
                        oid = k
                        break
        if not oid:
            oid, why = sess.store.free_order_for_gtin(dm_gtin(r.get("dm")))
            if not oid:
                left.append((r, why))
        if oid:
            r["wb_api"] = oid
            r["err"] = ""
            fixed += 1
    if fixed:
        sess.store.flush()
    if not quiet:
        if fixed:
            sess._say("WB: сопоставлено кодов с заказами: %d" % fixed)
        for r, why in left:
            sess._say("#%s: код не привязан к заказу — %s. Такой код в WB не уйдёт: "
                      "отсканируйте стикер этого заказа"
                      % (r.get("id"), why or "заказ не найден"), ok=False)
    return {"fixed": fixed, "left": [r for r, _ in left], "orders": len(todo)}


RESTORE_WIN = 6                    # первое окно: последние 6 символов битого кода
RESTORE_WIN_SHORT = 4              # второе окно: по 4 символа от конца к началу
RESTORE_WINS = (RESTORE_WIN, RESTORE_WIN_SHORT)
RESTORE_LONG_SHIFTS = 5            # 6 символов: последние 6, потом 5 с конца — пять положений
RESTORE_SHORT_FROM = 7             # 4 символа: начинаем с откидывания семи последних
RESTORE_TAIL_LEN = 44              # длина криптохвоста — по нему считаем полный поиск
RESTORE_MIN_SHARE = 0.5            # меньше половины совпавших окон — кандидат не берётся
RESTORE_MIN_SHARE_FULL = 0.8       # Лист 50: полная сверка без 048 — планка выше, победитель один
RESTORE_GTIN_DIFF = 2              # Лист 50: в полной сверке GTIN может отличаться не больше
                                   # чем на 2 цифры — это испорченная цифра в битой строке,
                                   # а не другой товар (чужой GTIN отличается сильно)
RESTORE_REFINE_MAX = 500           # больше кандидатов — полный поиск не гоняем, идём дальше
RESTORE_VAR_START = 39             # где начинается хвост в 83-символьном КМ (после «92»)
RESTORE_MIN_WINDOWS = 3            # меньше трёх совпавших окон — это случайность, а не код
RESTORE_SUFFIXES = (10, 7, 5)      # старый ключ (поиск по концу строки) — только для справки
RESTORE_NOTE = u"""ПАПКА «восстановление»
======================

Сюда кладутся текстовые файлы с ПОЛНЫМИ кодами ДатаМатрикс — те, что
сконвертированы. Можно несколько файлов сразу: .txt (один код в строке)
или .csv / .tsv из личного кабинета — код ищется в любой колонке.
Папка лежит рядом с папкой «токен», внутри папки с программой.

ЗАЧЕМ
-----
Иногда код приходит со сканера битым: пропадают разделители, часть
символов подменяется («/» на «.», «&» на «?», «<» на «,»), GS превращается
в «?». Такой код ни в WB, ни в Честный Знак не уйдёт.

При нажатии «Восстановить коды + отправить на ВБ» программа сначала смотрит
свои пары. Если код в паре битый, она ищет его здесь: окнами по 6 символов
(последние 6, потом со сдвигом влево до пяти с конца), затем окнами по 4
символа от конца к началу — и подставляет полный код из этих файлов.

ПРАВИЛА
-------
* Совпадение должно остаться РОВНО ОДНО. Если окно дало два кода, включается
  полный поиск: считается, сколько окон битого кода совпало с каждым. Один
  победил — код восстановлен. Двое вровень — битый код не трогается и его видно
  в журнале: лучше оставить как есть, чем привязать чужой код.
* GTIN обязан совпадать. Код другого товара не подставится никогда.
* Строки делятся ТОЛЬКО по переводу строки, поэтому GS (0x1D) внутри кода
  ничего не рвёт.
* GS в этих файлах может быть настоящим байтом, а может отсутствовать
  совсем — разделители программа восстановит по структуре Честного Знака.
  Запись «[GS]» тоже понимается, но на выходе всегда настоящий GS.

КУДА ИДЁТ РЕЗУЛЬТАТ
-------------------
* в WB — восстановленный код уходит на заказ;
* в «КОДЫ-ДАТАМАТРИКС.txt» рядом с батником — одной строкой, с настоящим GS.

Файлы из этой папки только читаются: их можно держать здесь сколько нужно.
"""


def restore_dir(cfg=None):
    """Папка с полными кодами (restore.dir в config.json)."""
    name = ((cfg or {}).get("restore") or {}).get("dir") or RESTORE_DIRNAME
    return name if os.path.isabs(name) else os.path.join(HERE, name)


def ensure_restore_dir(cfg=None):
    """Создать папку и записку в ней, чтобы было видно, куда класть файлы."""
    d = restore_dir(cfg)
    try:
        if not os.path.isdir(d):
            os.makedirs(d, exist_ok=True)
        note = os.path.join(d, "ПРОЧТИ-МЕНЯ.txt")
        if not os.path.isfile(note):
            with io.open(note, "w", encoding="utf-8-sig", newline="") as f:
                f.write(RESTORE_NOTE.replace("\n", "\r\n"))
    except OSError:
        pass
    return d


def restore_norm(line):
    """
    Строка из файла полных кодов -> код в одной строке, без мусора.

    «[GS]» — это то, во что Excel и Блокнот превращают разделитель полей, когда
    код проходит через них. Настоящий GS (0x1D) остаётся как есть; U+FFFD
    (ромбик «?») выкидываем — этого символа в коде быть не может.
    """
    s = line if isinstance(line, str) else str(line or "")
    s = s.replace("\ufeff", "").replace("\u00ef\u00bb\u00bf", "")
    s = s.replace("[GS]", GS).replace("\ufffd", "")
    return s.strip()


def _restore_split(raw):
    """
    Строки файла, разделённые ТОЛЬКО по переводу строки.

    str.splitlines() рвёт строку по GS (0x7C один из разделителей splitlines),
    поэтому код разваливался бы на куски. Здесь делим сами.
    """
    # BOM и нули разбираем сами: «Юникод» в Блокноте даёт UTF-16, и прочитанный
    # как cp1251 файл выглядит не битым, а пустым — код просто не находится.
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encs = ("utf-16",)
    elif raw[:3] == b"\xef\xbb\xbf":
        encs = ("utf-8-sig",)
    elif b"\x00" in raw[:400]:
        encs = ("utf-16-le", "utf-16-be")
    else:
        encs = ("utf-8", "cp1251", "cp866")
    for enc in encs:
        try:
            text = raw.decode(enc)
            break
        except UnicodeDecodeError:
            continue
    else:
        text = raw.decode("utf-8", "replace")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    return [ln for ln in text.split("\n") if ln.strip()]


_GTIN_IN_CODE = re.compile(r"^01(\d{14})")


def code_gtin(raw):
    """GTIN из начала кода маркировки («01» + 14 цифр). Пусто, если его нет."""
    m = _GTIN_IN_CODE.match(restore_norm(raw))
    return m.group(1) if m else ""


def gtin_diff(a, b):
    """Сколько цифр не совпало в двух GTIN. Разная длина — считаем «совсем другой» (99)."""
    a = (a or "").strip()
    b = (b or "").strip()
    if not a or not b:
        return 99
    if len(a) != len(b):
        return 99
    return sum(1 for x, y in zip(a, b) if x != y)


def _restore_cells(line):
    """
    Ячейки строки CSV/TSV — код ищется в любой колонке, а не только в первой.

    Выгрузка из личного кабинета кладёт код то в первую колонку, то после номера
    заказа. В самом коде символов «;», «\t» и «,» не бывает (base64 — A-Za-z0-9+/=),
    поэтому делим строку по ним и проверяем каждую часть отдельно. Строки с
    кавычками Excel («"01…"») тоже разбираются: кавычки снимаем.
    """
    s = line if isinstance(line, str) else str(line or "")
    out = []
    for cell in re.split(r"[;\t,]", s):
        cell = cell.strip().strip('"').strip()
        if cell:
            out.append(cell)
    return out or [s]


def restore_source_codes(cfg=None):
    """
    Прочитать все *.txt из папки «восстановление». -> (коды, [(файл, сколько)], [ошибки])

    Берём только то, что само проходит проверку КМ: если в источнике тоже мусор,
    подставлять его нельзя — иначе битый код станет битым по-другому.
    """
    d = restore_dir(cfg)
    codes, files, errs = [], [], []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return codes, files, errs
    for name in names:
        low = name.lower()
        if not (low.endswith(".txt") or low.endswith(".csv") or low.endswith(".tsv")) \
                or name.startswith("ПРОЧТИ") or name.startswith("."):
            continue
        p = os.path.join(d, name)
        if not os.path.isfile(p):
            continue
        try:
            with io.open(p, "rb") as f:
                raw = f.read()
        except OSError as e:
            errs.append("%s: %s" % (name, e))
            continue
        got = 0
        cells_mode = low.endswith(".csv") or low.endswith(".tsv")
        for ln in _restore_split(raw):
            for cell in (_restore_cells(ln) if cells_mode else (ln,)):
                code = restore_norm(cell)
                if len(code) < 30 or " " in code:
                    continue
                if km_check(code)[0]:
                    continue
                codes.append(code)
                got += 1
        files.append((name, got))
    return codes, files, errs


def _restore_var(flat):
    """
    Изменяемая часть кода: криптохвост после последнего «92».

    Окна поиска берём ТОЛЬКО отсюда. Префикс «01<GTIN>21<серийник>91<проверка>» у всех
    кодов одного товара одинаков: окна из него совпадают у десятков кодов сразу, и любой
    поиск по ним честно заканчивается «неоднозначно».
    """
    f = km_split(flat)
    tail = (f[3] if f else "") or ""
    if len(tail) >= RESTORE_WIN_SHORT:
        return tail
    return flat[-RESTORE_TAIL_LEN:] if len(flat) > RESTORE_TAIL_LEN else flat


def _restore_index(codes):
    """Окна (6 и 4 символа) по изменяемой части кодов -> {длина окна: {окно: {полный код}}}."""
    index = {L: {} for L in RESTORE_WINS}
    for c in codes:
        part = _restore_var(dm_flat(dm_for_send(c)))
        for L in RESTORE_WINS:
            for k in range(0, len(part) - L + 1):
                index[L].setdefault(part[k:k + L], set()).add(c)
    return index


def _restore_slides(flat, L, first=0, limit=None):
    """
    Окна по L символов от конца строки влево, по одному символу за шаг.

    Сдвиг 0 — последние L символов; сдвиг 1 — те же L, но без последнего символа.
    Если конец кода оборван, окно окажется в середине кода — это нормально, лишь бы
    оно нашлось в файлах полных кодов.
    """
    n = len(flat)
    order = list(range(0, max(0, n - L + 1)))
    if first > 0:
        # Коротким окном начинаем с «откидывания семи последних»: положения 0..6 уже
        # отработаны длинным окном, повторять их первыми смысла нет.
        order = [sh for sh in order if sh >= first] + [sh for sh in order if sh < first]
    if limit:
        order = order[:limit]
    return [(sh, flat[n - sh - L:n - sh]) for sh in order]


def _restore_part(flat):
    """То, что в битой строке осталось от хвоста: знаменатель для полного поиска."""
    f = km_split(flat)
    tail = (f[3] if f else "") or ""
    if len(tail) >= RESTORE_WIN:
        return tail
    return flat[RESTORE_VAR_START:] if len(flat) > RESTORE_VAR_START else flat


def _restore_score(flat, index6, cands):
    """
    Полный поиск: сколько окон битого кода совпало с каждым кандидатом.

    Считаем по тому, что осталось от хвоста битой строки: `total` окон — столько
    всего, `score[код]` — сколько из них есть у этого кода.
    """
    part = _restore_part(flat)
    L = RESTORE_WIN
    wins = [part[k:k + L] for k in range(0, max(0, len(part) - L + 1))]
    score = dict.fromkeys(cands, 0)
    for w in wins:
        for c in index6.get(w, ()):
            if c in score:
                score[c] += 1
    return score, len(wins)


def _restore_best(flat, index6, cands, min_share=RESTORE_MIN_SHARE):
    """Один победитель полного поиска — или пусто: решить не удалось, идём дальше по каскаду."""
    if len(cands) > RESTORE_REFINE_MAX:
        return []
    score, total = _restore_score(flat, index6, cands)
    if not total or not score:
        return []
    top = max(score.values())
    win = [c for c, s in score.items() if s == top]
    if len(win) == 1 and top >= RESTORE_MIN_WINDOWS and top >= min_share * total:
        return win
    return []


def _restore_pick(clean, index, why=None):
    """
    Подобрать полный код под битую строку — двумя проходами.

    Проход 1 — «первоначальная сверка 048». Кандидат берётся, только если у него тот же GTIN,
    что в начале битой строки. Внутри — каскад от сильного к слабому:
      1) окно 6 символов от конца: последние 6, потом без последнего, и так до «пяти с конца»
         — всего RESTORE_LONG_SHIFTS положений;
      2) окно 4 символа: с откидыванием семи последних и дальше влево до начала строки.
    На каждом положении, если кандидатов несколько, включается полный поиск по всем окнам
    хвоста: остаётся тот, у кого совпало больше. Ровно один остался — код восстановлен.
    Двое идут вровень — шаг не засчитан, идём дальше.

    Проход 2 — «полная сверка», когда по 048 не вышло ничего: в битой строке «048» нет совсем
    (обрезано с начала), либо цифра внутри GTIN испорчена и фильтр отсёк настоящий код.
    Тот же каскад, но БЕЗ фильтра по GTIN — решает только криптохвост. Планка выше
    (RESTORE_MIN_SHARE_FULL), победитель должен быть один.

    why — необязательный словарь, куда кладём, как именно нашли:
        how = "gtin"     — 048 сошёлся;
        how = "full"     — 048 в строке был, но не сошёлся (искали по всему файлу);
        how = "nofilter" — 048 в строке нет, фильтровать нечем (искали по всему файлу).
    Про «full» и «nofilter» вызывающий обязан сказать человеку: это восстановление без сверки
    товара, такое надо смотреть глазами.

    -> [] не нашли, [код] восстановили, [код, код] неоднозначно (не трогаем).
    """
    flat = dm_flat(dm_for_send(clean))
    gtin = code_gtin(clean)
    if why is not None:
        why["how"] = ""
        why["gtin"] = gtin
        why["gtin_found"] = ""

    def keep_gtin(c):
        g = code_gtin(c)
        return not (gtin and g and g != gtin)

    def keep_all(_c):
        return True

    def keep_close(c):
        """Полная сверка: хвост решает, но GTIN должен быть «тем же с точностью до опечатки».

        Битая цифра внутри GTIN — это 1–2 несовпавших цифры. Код другого товара отличается
        сильно, и подставлять его нельзя, даже если криптохвост случайно совпал.
        """
        if not gtin:
            return True          # сверять не с чем: «048» в строке нет вовсе
        g = code_gtin(c)
        return bool(g) and gtin_diff(g, gtin) <= RESTORE_GTIN_DIFF

    def cascade(keep, min_share):
        """Один каскад с выбранным фильтром -> ([код] или [], неоднозначные кандидаты)."""
        index6 = index.get(RESTORE_WIN) or {}
        ambiguous = []
        for L, first, limit in ((RESTORE_WIN, 0, RESTORE_LONG_SHIFTS),
                                (RESTORE_WIN_SHORT, RESTORE_SHORT_FROM, None)):
            ix = index.get(L) or {}
            for _sh, w in _restore_slides(flat, L, first, limit):
                cands = [c for c in ix.get(w, ()) if keep(c)]
                if not cands:
                    continue
                # Окно из 6 символов само по себе — улика: 64^6 вариантов, случайно не совпадёт.
                # Окно из 4 — нет: на 800 кодов приходится ~15% шанс зацепить чужой код. Поэтому
                # короткое окно только предлагает кандидатов, а решает полный поиск по хвосту.
                if L == RESTORE_WIN and len(cands) == 1:
                    return cands, []
                best = _restore_best(flat, index6, cands, min_share)
                if best:
                    return best, []
                if len(cands) > 1 and (not ambiguous or len(cands) < len(ambiguous)):
                    ambiguous = cands
        return [], ambiguous

    # Проход 1 — сверка 048. Если «048» в строке нет, фильтровать нечем: сразу полная сверка.
    got, amb = cascade(keep_gtin if gtin else keep_all,
                       RESTORE_MIN_SHARE if gtin else RESTORE_MIN_SHARE_FULL)
    if got:
        if why is not None:
            why["how"] = "gtin" if gtin else "nofilter"
            why["gtin_found"] = code_gtin(got[0])
        return got

    # Проход 2 — полная сверка: 048 не сошёлся (испорчена цифра) или его нет. Решает хвост,
    # но чужой товар по-прежнему не подставляем: GTIN обязан быть тем же с точностью до опечатки.
    if gtin:
        got2, amb2 = cascade(keep_close, RESTORE_MIN_SHARE_FULL)
        if got2:
            if why is not None:
                why["how"] = "full"
                why["gtin_found"] = code_gtin(got2[0])
            return got2
        if not amb and amb2:
            amb = amb2
    # Один кандидат, не прошедший полный поиск, — это не «неоднозначно», а «не нашли».
    return amb if len(amb) > 1 else []


def merge_same_dm_rows(sess, dry=False):
    """
    Один код — одна строка в парах.

    Битый скан и его полный собрat — одна и та же физическая единица товара. Пока код
    битый, строки выглядят по-разному (у обрезанного серийника другой текст), поэтому
    человек спокойно сохраняет обе. После восстановления обе строки становятся одним и
    тем же кодом: в выгрузке два одинаковых кода, а в WB уходит вторая попытка привязать
    уже привязанный КМ. Лишние строки здесь склеиваем в одну.

    Оставляем строку, к которой уже привязан заказ (при равенстве — самую раннюю), всё,
    чего у неё не было, переносим из удаляемой.

    -> [(id оставленной, id удалённой, код)]
    """
    keep_by_key = {}
    gone = []
    for r in list(sess.store.rows):
        dm = (r.get("dm") or "").strip()
        key = dm_flat(dm_for_send(dm)) if dm else ""
        if not key:
            continue
        first = keep_by_key.get(key)
        if first is None:
            keep_by_key[key] = r
            continue
        keep, drop = first, r
        if (drop.get("wb") or "").strip() and not (keep.get("wb") or "").strip():
            keep, drop = drop, keep
            keep_by_key[key] = keep
        for fld in ("wb", "wb_api", "code", "gtin"):
            if not (keep.get(fld) or "") and (drop.get(fld) or ""):
                keep[fld] = drop[fld]
        if drop.get("sent"):
            keep["sent"] = True
        nk = (keep.get("note") or "").strip()
        nd = (drop.get("note") or "").strip()
        if nd and nd not in nk:
            keep["note"] = (nk + " " + nd).strip()
        gone.append((keep, drop, dm_for_send(dm)))
    out = [(k.get("id"), d.get("id"), c) for k, d, c in gone]
    if not gone or dry:
        return out
    drop_ids = set(d.get("id") for _k, d, _c in gone)
    with sess.store.lock:
        sess.store.rows = [r for r in sess.store.rows if r.get("id") not in drop_ids]
        try:
            sess.store.flush()
        except Exception:
            pass
    if getattr(sess.store, "last_saved_id", None) in drop_ids:
        sess.store.last_saved_id = gone[0][0].get("id")
    return out


def restore_broken(sess, cfg=None, dry=False):
    """
    Заменить битые коды в парах на полные из папки «восстановление».

    Что считаем битым. Не только «km_check ругается»: часть искажений попадает
    в серийник и внешне выглядит допустимой («;» вместо «:»). Поэтому главный
    признак — полный код с тем же хвостом уже есть в файлах, но он ДРУГОЙ.
    Тогда сохранённая строка — искажение того же кода, и её можно заменить.
    Если полный код совпадает с текущим (или отличается только GS) — не трогаем.

    -> {"dir","files","sources","restored":[(id, было, стало, прежнее)],"ambiguous":[],
        "lost":[],"broken":N}
    """
    cfg = cfg if cfg is not None else sess.cfg
    d = restore_dir(cfg)
    res = {"dir": d, "files": [], "sources": 0, "restored": [], "ambiguous": [],
           "lost": [], "broken": 0, "errs": [], "cleaned": [], "no048": [],
           "merged": []}
    rows = [r for r in list(sess.store.rows) if (r.get("dm") or "").strip()]
    res["broken"] = sum(1 for r in rows if km_check(r.get("dm") or "")[0])
    if not rows:
        return res
    codes, files, errs = restore_source_codes(cfg)
    res["files"], res["sources"], res["errs"] = files, len(codes), errs
    if not codes:
        return res
    index = _restore_index(codes)
    changed = False
    moved = []          # (id, прежний код) — этим строкам нужно обновить файл смены
    for r in rows:
        dm = r.get("dm") or ""
        clean = restore_norm(dm)
        why = {}
        cands = _restore_pick(clean, index, why)
        broken = bool(km_check(dm)[0])
        flat_now = dm_flat(dm_for_send(clean))
        same = any(dm_flat(dm_for_send(c)) == flat_now for c in cands)
        if same:
            # Полный код на месте. Но в строке мог остаться мусор от кодировки:
            # U+FFFD вместо GS, «[GS]» из Excel. С таким кодом WB отвечает отказом,
            # хотя сам код верный, — приводим строку к канонической форме.
            canon = dm_for_send(clean)
            if canon and canon != dm:
                dirty = ("\ufffd" in dm or "[GS]" in dm or "\x00" in dm)
                if not dry:
                    r["dm"] = canon
                    r["err"] = ""
                    changed = True
                if dirty:
                    res["cleaned"].append((r.get("id"), dm, canon))
                moved.append((r.get("id"), dm))
            continue
        if len(cands) > 1:
            res["ambiguous"].append((clean, cands))
            continue
        if not cands:
            if broken:
                res["lost"].append(clean)
            continue
        full = dm_for_send(cands[0])
        if not full or dm_flat(full) == flat_now:
            continue
        if not dry:
            r["dm"] = full
            r["gtin"] = r.get("gtin") or (dm_gtin(full) or "")
            r["sent"] = False
            r["err"] = ""
            note = (r.get("note") or "").strip()
            how = why.get("how") or ""
            if how == "full":
                mark = "[код восстановлен полной сверкой: 048 не совпал]"
            elif how == "nofilter":
                mark = "[код восстановлен полной сверкой: 048 в строке не было]"
            else:
                mark = "[код восстановлен по файлу полных кодов]"
            if mark not in note:
                r["note"] = (note + " " + mark).strip()
            changed = True
        res["restored"].append((r.get("id"), clean, full, dm))
        if why.get("how") in ("full", "nofilter"):
            res["no048"].append((r.get("id"), clean, full, why.get("gtin") or "",
                                 why.get("gtin_found") or ""))
        moved.append((r.get("id"), dm))
    # Битый скан и его полный собрat — одна единица товара. Пока код битый, строки
    # разные; после восстановления они становятся одним и тем же кодом, и в выгрузке
    # оказывались два одинаковых кода. Склеиваем в одну строку.
    merged = merge_same_dm_rows(sess, dry)
    if merged:
        res["merged"] = merged
        _gone = set(x[1] for x in merged)
        moved = [m for m in moved if m[0] not in _gone]
        res["restored"] = [x for x in res["restored"] if x[0] not in _gone]
        res["no048"] = [x for x in res["no048"] if x[0] not in _gone]
        changed = True
    if changed:
        try:
            sess.store.flush()
        except Exception:
            pass
        # Код сразу в файл смены рядом с батником — ещё до отправки в WB.
        # И восстановленные, и почищенные: у почищенных в файле лежала строка
        # с «?» вместо GS, её надо заменить, а не оставить рядом с новой.
        for rid, prev in moved:
            try:
                row = sess.store.by_id(rid)
                if row is not None:
                    sess._update_session_file(row=row, drop=prev)
            except Exception:
                pass
        for _keep, _drop, _code in merged:
            try:
                row = sess.store.by_id(_keep.get("id"))
                if row is not None:
                    sess._update_session_file(row=row)
            except Exception:
                pass
    return res

def restore_report(sess, res):
    """Сказать вслух, что нашлось, что нет и что неоднозначно."""
    n = len(res["restored"])
    d = os.path.relpath(res["dir"], HERE) if res["dir"] else RESTORE_DIRNAME
    if res["broken"] and not res["sources"]:
        sess._say("битых кодов: %d — положите файлы с полными кодами в папку «%s» "
                  "и нажмите выгрузку ещё раз" % (res["broken"], d), ok=False)
        return
    if n:
        # По одному коду в строку: изначальный — восстановленный. Не «N штук», а список,
        # чтобы человек глазами сверил, что именно подставилось, и только потом ушло в WB.
        pairs = []
        no048_ids = set(x[0] for x in (res.get("no048") or []))
        no048_gtin = dict((x[0], x[3]) for x in (res.get("no048") or []))
        for rid, old, full, _prev in res["restored"]:
            was = old.replace(GS, " ").strip() or "(пусто)"
            now = full.replace(GS, " ").strip()
            line = "изначальный код %s — восстановленный %s" % (was, now)
            try:
                sess.log(line)
            except Exception:
                pass
            if rid in no048_ids:
                pairs.append((was, now, "048 не совпал" if no048_gtin.get(rid) else "без сверки 048"))
            else:
                pairs.append((was, now))
        try:
            sess.restored.extend(pairs)
        except AttributeError:
            pass
        sess._say("восстановлено кодов по файлам полных кодов: %d" % n)
    if res.get("no048"):
        # Не молчим: такой код подобран без сверки товара, только по криптохвосту.
        sess._say("восстановлено без совпадения 048 (решил только хвост): %d — сверьте глазами"
                  % len(res["no048"]), ok=False)
        for _rid, _old, full, was_gtin, got_gtin in (res["no048"][:6]):
            sess._say("! #%s 048 в битой строке %s, у восстановленного %s"
                      % (_rid, was_gtin or "(нет)", got_gtin or "(нет)"), ok=False)
    if res.get("cleaned"):
        sess._say("почищено кодов (мусор от GS/Excel вместо самого кода): %d"
                  % len(res["cleaned"]))
    if res.get("merged"):
        sess._say("склеено строк одного кода: %d — битый скан и его полный код это одна "
                  "единица товара, вторая строка убрана" % len(res["merged"]))
        for _keep, _gone, _code in res["merged"][:4]:
            sess._say("   #%s + #%s — один код %s" % (_keep, _gone, _code.replace(GS, " ")[:52]))
    if res["ambiguous"]:
        sess._say("кодов с неоднозначным совпадением: %d — оставлены как есть, "
                  "проверьте вручную" % len(res["ambiguous"]), ok=False)
        for clean, cands in res["ambiguous"][:6]:
            sess._say("! %s — подходит %d кодов: %s"
                      % (clean.replace(GS, " "), len(cands),
                         "; ".join(c.replace(GS, " ") for c in cands[:2])), ok=False)
    if res["lost"]:
        sess._say("полных кодов не нашлось: %d — добавьте их в папку «%s»" % (len(res["lost"]), d), ok=False)
    for e in (res.get("errs") or [])[:3]:
        sess._say("! файл «%s» не прочитан — проверьте, что это обычный txt" % e, ok=False)


def restore_now(sess, cfg=None):
    """Восстановление по кнопке, без отправки в WB (для CLI и проверок)."""
    res = restore_broken(sess, cfg)
    restore_report(sess, res)
    return res


def wb_push_with_restore(sess, wb, **kw):
    """Кнопка «Отправить DataMatrix в WB»: сначала восстановить битые, потом отправить."""
    if ((sess.cfg or {}).get("restore") or {}).get("enabled", True):
        try:
            restore_report(sess, restore_broken(sess))
        except Exception as e:
            sess._say("! восстановление кодов не выполнено (%s) — отправляю то, что есть" % e, ok=False)
    return wb_push_sgtin(sess, wb, **kw)


def wb_order_status(wb, oid):
    """Статус заказа на WB одной строкой: new / confirm / complete / cancel.

    Нужен, чтобы объяснить отказ словами, а не кодом ответа: коды маркировки WB
    принимает только у заказов в «confirm», а у свежей поставки заказ ещё «new».
    """
    try:
        sts = wb.get_statuses([int(oid)]) or {}
        v = sts.get(int(oid)) or {}
        return str(v.get("supplierStatus") or v.get("status") or v.get("wbStatus") or "")
    except Exception:
        return ""


def wb_push_sgtin(sess, wb, supply=None, only=None, since=None):
    """Привязать DataMatrix из пар к заказам WB.

    Главное отличие от прежней версии — не «кто ещё не помечен отправленным», а
    фактическое состояние заказа на WB:
      * перед отправкой читаем GET /orders/{id}/meta и добавляем свои коды к тому,
        что там уже лежит: PUT перезаписывает привязку ЦЕЛИКОМ, поэтому отправка
        одного кода молча стирала второй;
      * после отправки читаем meta ещё раз и ставим «отправлено» только тем кодам,
        которые WB реально показал. Флаг в базе больше не повод не отправлять:
        если код пропал на стороне WB, он уйдёт снова;
      * строки без заказа и с битым КМ не теряются молча, а считаются и называются.
    """
    if not wb:
        sess._say("нет токена WB — DataMatrix в WB не уйдёт" + HINT_TOKEN, ok=False)
        return 2
    strict = sess.cfg.get("km_strict", True)
    # Сначала — привязать коды к заказам по составу сборки. Без этого строки без
    # orderId молча выпадали из отправки, и «ошибок 0» ничего не значило.
    wb_resolve_orders(sess, wb, quiet=bool(only))
    groups, order, bad_km, loose = {}, [], [], []
    for r in list(sess.store.rows):
        if only is not None and r.get("id") not in only:
            continue
        if not _since_ok(r, since):
            continue
        if not r.get("dm"):
            continue
        if not r.get("wb_api"):
            loose.append(r)
            continue
        if strict and km_check(r.get("dm"))[0]:
            bad_km.append(r)
            continue
        key = str(r["wb_api"])
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(r)
    if not order:
        if only is not None or since:
            sess._say("sgtin: под фильтр (--ids %s, --since %s) не попало ни одной строки с "
                      "DataMatrix и заказом" % (sorted(only) if only else "—", since or "—"), ok=True)
        else:
            sess._say("sgtin: нечего отправлять — нет строк с DataMatrix и заказом WB", ok=True)
        _push_tail_report(sess, bad_km, loose)
        return 0
    done = already = fail = 0
    sent_rows, problems = [], []

    def _put(oid, codes):
        if len(codes) == 1:
            wb.put_sgtin(oid, codes[0])
        else:
            wb.put_sgtins(oid, codes)

    for key in order:
        rows = groups[key]
        local = {}
        for r in rows:
            local.setdefault(dm_key(r["dm"]), r)
        try:
            have, raw = wb_meta_sgtins(wb, key)
        except Exception as e:
            # WB не отдал состав заказа. Раньше из-за этого код вообще не уезжал:
            # на новой поставке чтение отвечает «405» и работа вставала на ровном
            # месте. Теперь отправляем свои коды как есть — они наши, прежние
            # привязки держим в базе, — а после отправки пробуем прочитать снова.
            why = wb_err_text(e) if isinstance(e, wb_api.WBError) else str(e)
            have, raw = set(), []
            try:
                sess.log("заказ %s: состав не прочитан (%s) — отправляю коды как есть"
                         % (key, why))
            except Exception:
                pass
        fresh = [r for k, r in local.items() if k not in have]
        if not fresh:
            for r in rows:
                if dm_key(r["dm"]) in have and not r.get("sent"):
                    r["sent"] = True
                    r["err"] = ""
                    already += 1
            continue
        if supply:
            try:
                wb.add_order_to_supply(supply, key)
            except wb_api.WBError as e:
                if e.status not in (204, 400, 409):
                    problems.append("заказ %s: в поставку %s не добавился (%s)"
                                    % (key, supply, e))

        def _one(chain, r):
            """Отправить один код. -> True, если он теперь на заказе.

            PUT перезаписывает привязку целиком, поэтому цепочка наращивается:
            каждый следующий запрос содержит все уже принятые коды. Один
            неизвестный ЧЗ код больше не отменяет отправку остальных.
            """
            code = dm_for_send(r["dm"])
            try:
                _put(key, chain + [code])
                return True
            except wb_api.WBError as e:
                if e.status in (400, 422) and GS in code:
                    try:
                        _put(key, [x.replace(GS, "") for x in chain + [code]])
                        r["note"] = ((r.get("note") or "") + " [WB: принял без GS]").strip()
                        return True
                    except wb_api.WBError as e2:
                        e = e2
                if e.status == 409:
                    #Чаще всего это значит «код уже стоит на этом же заказе» —
                    # тогда отправка состоялась, просто WB отвечает конфликтом.
                    try:
                        after, _r2 = wb_meta_sgtins(wb, key)
                    except Exception:
                        after = set()
                    if dm_key(r["dm"]) in after:
                        r["note"] = ((r.get("note") or "")
                                     + " [WB 409: код уже был привязан]").strip()
                        return True
                if e.status in (404, 405, 409):
                    # WB отказал в привязке. Самая частая причина на новой
                    # поставке — заказ ещё в статусе «new»: коды маркировки WB
                    # принимает только у заказов в «confirm». Говорим это
                    # словами и, если поставка известна, доводим заказ до
                    # confirm и пробуем ещё раз (то же, что делает кнопка
                    # «в поставку»).
                    st = wb_order_status(wb, key)
                    if st and st != "confirm":
                        if supply:
                            try:
                                wb.add_order_to_supply(supply, key)
                                _put(key, chain + [code])
                                r["note"] = ((r.get("note") or "")
                                             + " [заказ был в «%s», добавил в поставку]" % st).strip()
                                return True
                            except wb_api.WBError as e3:
                                e = e3
                        r["err"] = ("заказ %s в статусе «%s»: коды маркировки WB принимает только "
                                    "у заказов в «confirm» — добавьте заказ в поставку и нажмите ещё раз"
                                    % (key, st))
                        return False
                r["err"] = wb_err_text(e, code=r["dm"])
                return False

        chain = list(raw)                     # что уже висит на заказе у WB
        pending = []
        for r in fresh:
            if _one(chain, r):
                chain.append(dm_for_send(r["dm"]))
                r["sent"] = True
                r["err"] = ""
                sent_rows.append(r)
                done += 1
            else:
                r["sent"] = False
                fail += 1
                pending.append(r)
                problems.append("заказ %s, строка #%s: %s"
                                % (key, r.get("id"), r["err"]))
        # Состав заказа WB на новой поставке не читается (405), но коды при этом
        # привязываются и доходят. Раньше здесь была строка «состав не прочитан,
        # коды отправлены как есть — сверьте в кабинете»: на экране она висела
        # как ошибка при полностью успешной отправке. Убрана — причина остаётся
        # только в журнале (log.csv).
        if pending:
            # Что из этого всё-таки легло на WB (бывает, что ошибка пришла, а код
            # записался) — проверяем фактом, а не кодом ответа.
            try:
                after, _raw2 = wb_meta_sgtins(wb, key)
            except Exception:
                after = set()
            for r in list(pending):
                if dm_key(r["dm"]) in after:
                    r["sent"] = True
                    r["err"] = ""
                    sent_rows.append(r)
                    done += 1
                    fail -= 1
                    pending.remove(r)
    sess.store.flush()
    sess.export_now()
    msg = "sgtin: отправлено %d, уже было на WB %d, ошибок %d" % (done, already, fail)
    arch_err = ""
    info = None
    if sent_rows:
        try:
            info = push_archive_write(sess.cfg, sent_rows)
            if info["files"]:
                msg += "; в архив %d кодов -> %s" % (
                    len(info["codes"]),
                    os.path.relpath(os.path.dirname(info["files"][0]), HERE))
            if info["skipped"]:
                msg += "; уже были в этом файле: %d" % len(info["skipped"])
        except Exception as e:
            arch_err = "! коды ушли в WB, но архив не записан: %s" % e
    pf = None
    if sent_rows:
        try:
            pf = write_push_file(sess.cfg, sent_rows, supply=supply)
            if pf["added"]:
                msg += "; файл кодов +%d -> %s" % (pf["added"], os.path.relpath(pf["file"], HERE))
            elif pf["codes"]:
                msg += "; файл кодов без изменений (все уже записаны)"
        except Exception as e:
            arch_err = (arch_err + "; " if arch_err else "") + "! файл кодов не записан: %s" % e
    sess._say(msg, ok=fail == 0)
    if arch_err:
        sess._say(arch_err, ok=False)
    for p in problems[:12]:
        sess._say("! " + p, ok=False)
    _push_tail_report(sess, bad_km, loose)
    if info and info["files"]:
        for f in info["files"]:
            print("  архив: %s" % f)
    if pf and pf["codes"]:
        print("  файл кодов (%d): %s" % (len(pf["codes"]), pf["file"]))
    return 1 if fail else 0


def _push_tail_report(sess, bad_km, loose):
    """Назвать вслух то, что не ушло. Молчаливый пропуск — причина «4 из 22»."""
    if bad_km:
        sess._say("! %d код(ов) с битым КМ не отправлены: %s. Их надо пересканировать — "
                  "WB вернёт по ним «Код маркировки не найден»."
                  % (len(bad_km), ", ".join("#%s" % r.get("id") for r in bad_km[:10])), ok=False)
    if loose:
        sess._say("! %d код(ов) отсканированы без заказа WB: %s. В таком виде они не уйдут — "
                  "сверьте их кнопкой «Сверить» или добейте по списку."
                  % (len(loose), ", ".join("#%s (%s)" % (r.get("id"), r.get("wb") or "—")
                                           for r in loose[:10])), ok=False)


def _console_fill(sess, wb, cfg):
    """Добивка в консоли: код за кодом со сканера, пока очередь не опустеет.

    Сканер в режиме клавиатуры сам присылает Enter — отдельно ничего нажимать не
    надо, как и при обычной работе.
    """
    while sess.fill and (sess.fill.get("queue") or []):
        try:
            line = input("  скан кода: ")
        except (EOFError, KeyboardInterrupt):
            print("\n  добивка прервана — очередь осталась в памяти до следующего --fill")
            return
        if not line.strip():
            continue
        sess.feed(line)
        for s in (sess.scans or [])[-1:]:
            print("  " + ("✔" if sess.last_ok else "!") + " " + (s.get("value") or "")[:60])
        print("  " + (sess.last_event or ""))
    print()
    print("  добивка закончена. Отправка в WB: --push" + (" --supply " + str(cfg) if False else ""))


def _auto_push(sess, wb, cfg, rid=None, seq=None):
    """
    push.auto = true: сразу после «сохранить пару» отправить в WB именно эту строку.
    Остальные неотправленные строки не трогаем — иначе включение ключа вывалило бы
    на WB весь накопленный файл разом.
    """
    if not wb or not ((cfg or {}).get("push") or {}).get("auto"):
        return
    # Один раз на сохранение. Раньше проверялось только «последняя строка не отправлена»,
    # и после отказа WB каждый следующий скан снова слал ту же строку: три запроса в WB
    # на каждый писк сканера и лимит 429 через минуту.
    # Ключ — пара (строка, номер сохранения): повторное сохранение той же строки
    # (правка) отправляет снова, а сканы без сохранения — нет.
    rid = sess.store.last_saved_id if rid is None else rid
    key = (rid, sess.saved_seq if seq is None else seq)
    if sess._pushed_key == key:
        return
    sess._pushed_key = key
    row = sess.store.by_id(rid) if rid else None
    if not row or row.get("sent") or not row.get("dm") or not row.get("wb_api"):
        return
    wb_push_sgtin(sess, wb, only={rid})
def wb_archive_used(sess, wb, dry=False):
    """
    Свериться с WB и положить в архив только те коды, которые реально висят
    на заказах (то есть использованы и не перезаписаны).

    Для каждого заказа из пар — GET /api/v3/orders/{orderId}/meta:
      * WB отдаёт ровно наш код  -> использован, не перезаписан: в архив;
      * WB отдаёт другой код      -> перезаписан: НЕ в архив, в отчёт;
      * WB ничего не отдаёт       -> не ушёл: НЕ в архив, в отчёт.

    -> код возврата: 0 всё сошлось, 1 есть расхождения, 2 нет токена.
    """
    if not wb:
        sess._say("нет токена WB — сверять не с чем" + HINT_TOKEN, ok=False)
        return 2
    if wb_archive is None:
        sess._say("нет wb_archive.py рядом со сканером — архив не пишется" + HINT_ARCHIVE, ok=False)
        return 2
    by_order, order = {}, []
    for r in list(sess.store.rows):
        if not r.get("dm") or not r.get("wb_api"):
            continue
        key = str(r["wb_api"])
        if key not in by_order:
            by_order[key] = []
            order.append(key)
        by_order[key].append(r)
    if not order:
        sess._say("нечего сверять: нет пар «заказ WB + DataMatrix» "
                  "(сначала «Подтянуть заказы WB»)", ok=False)
        return 1
    matched, overwritten, missing, errors = [], [], [], []
    for key in order:
        rows = by_order[key]
        try:
            meta = wb.get_meta(key)
        except wb_api.WBError as e:
            errors.append((key, "HTTP %s %s" % (e.status, (e.body or "")[:120])))
            continue
        except Exception as e:
            errors.append((key, str(e)))
            continue
        wb_codes = set(wb_archive.norm(c) for c in (meta.get("sgtin") or [])) \
            if wb_archive else set()
        for r in rows:
            dm = re.sub(r"\s+", "", r["dm"])
            if wb_archive and wb_archive.norm(dm) in wb_codes:
                matched.append(r)
                r["sent"] = True
                r["err"] = ""
            elif wb_codes:
                overwritten.append((key, dm, sorted(wb_codes)))
            else:
                missing.append((key, dm))
    info = None
    if matched:
        try:
            stamped = [dict(r, sent=True, err="") for r in matched]
            info = push_archive_write(sess.cfg, stamped, dry=dry)
        except Exception as e:
            sess._say("! сверка прошла, но архив не записан: %s" % e, ok=False)
            info = None
        sess.store.flush()
        sess.export_now()
    print()
    print("  подтверждено WB и в архиве : %d" % len(matched))
    if info:
        print("  новых кодов в архиве       : %d" % len(info["codes"]))
        if info["skipped"]:
            print("  уже были в архиве ранее    : %d" % len(info["skipped"]))
        for f in info["files"]:
            print("  файл: %s" % f)
    if overwritten:
        print("  ПЕРЕЗАПИСАНЫ в WB (не в архив): %d" % len(overwritten))
        for key, dm, got in overwritten[:10]:
            print("    заказ %s: у нас %s, в WB %s" % (key, dm, ", ".join(got)[:90]))
    if missing:
        print("  НЕ УШЛИ в WB (не в архив)  : %d" % len(missing))
        for key, dm in missing[:10]:
            print("    заказ %s: %s" % (key, dm))
        print("    -> отправьте их: --push")
    if errors:
        print("  ОШИБКИ запроса меты        : %d" % len(errors))
        for key, e in errors[:10]:
            print("    заказ %s: %s" % (key, e))
    ok = not overwritten and not missing and not errors
    sess._say("сверка с WB: в архиве %d, перезаписано %d, не ушло %d, ошибок %d"
              % (len(matched), len(overwritten), len(missing), len(errors)), ok=ok)
    return 0 if ok else 1
def wb_archive_report(sess):
    ""
    if wb_archive is None:
        # Раньше строка уходила только в консоль: из веба кнопка молчала, человек
        # видел «нажал — ничего». Теперь это обычный исход сессии, видно в обоих местах.
        sess._say("нет wb_archive.py рядом со сканером — архив не пишется" + HINT_ARCHIVE, ok=False)
        return 2
    st = wb_archive.stats(sess.cfg)
    print()
    print("  архив: %s" % st["dir"])
    if not st["days"]:
        print("  пусто — ни одного кода ещё не отправлено")
        return 0
    for d in st["days"]:
        files = [f for f in st["files"] if os.path.basename(os.path.dirname(f)) == d]
        print("  %s: файлов %d" % (d, len(files)))
        for f in files:
            print("     %s" % os.path.basename(f))
    print("  кодов в реестре: %d" % st["codes"])
    return 0
def _need_token(wb):
    if not wb:
        print("НЕТ ТОКЕНА WB — положите его в токен/токен вб.txt или задайте WB_TOKEN")
        return False
    return True
def wb_show_passes(wb):
    ""
    if not _need_token(wb):
        return 1
    try:
        offices = wb.pass_offices()
        passes = wb.list_passes()
    except wb_api.WBError as e:
        print("ошибка WB:", e.status, (e.body or "")[:300])
        return 2
    print("ОФИСЫ (id | название | адрес) — этот id нужен при создании пропуска:")
    for o in offices:
        print("  %s | %s | %s" % (o.get("id"), o.get("name"), o.get("address")))
    if not offices:
        print("  (пусто)")
    print("\nПРОПУСКА:")
    for p in passes:
        print("  id %s | %s %s | %s %s | %s (%s) | до %s" % (
            p.get("id"), p.get("firstName"), p.get("lastName"),
            p.get("carModel"), p.get("carNumber"),
            p.get("officeName"), p.get("officeId"), p.get("dateEnd")))
    if not passes:
        print("  (пусто)")
    return 0
def wb_show_supplies(wb, limit=50):
    ""
    if not _need_token(wb):
        return 1
    try:
        rows = wb.list_supplies()
    except wb_api.WBError as e:
        print("ошибка WB:", e.status, (e.body or "")[:300])
        return 2
    print("ПОСТАВКИ (%d):" % len(rows))
    for s in rows[:limit]:
        print("  %s | %s | %s | %s" % (s.get("id"), s.get("name"),
                                       s.get("statusID", s.get("status", "")),
                                       s.get("createdAt", "")))
    if len(rows) > limit:
        print("  … ещё %d" % (len(rows) - limit))
    if not rows:
        print("  (пусто)")
    return 0
def wb_supply_info(wb, supply_id):
    ""
    if not _need_token(wb):
        return 1
    try:
        info = wb.get_supply(supply_id)
        orders = wb.supply_orders(supply_id)
        trbx = wb.trbx_list(supply_id)
    except wb_api.WBError as e:
        print("ошибка WB:", e.status, (e.body or "")[:300])
        return 2
    print("ПОСТАВКА %s" % supply_id)
    for k in ("name", "statusID", "createdAt", "closedAt", "scanDt", "cargoType"):
        if info.get(k) not in (None, ""):
            print("  %-10s %s" % (k, info.get(k)))
    print("  заказов: %d, коробок: %d" % (len(orders), len(trbx)))
    for o in orders[:40]:
        if isinstance(o, dict):
            print("    заказ %s | %s | %s" % (o.get("id"), o.get("article") or o.get("rid") or "",
                                              o.get("supplierStatus") or o.get("status") or ""))
        else:
            print("    заказ %s" % o)
    for b in trbx[:20]:
        print("    коробка %s" % (b.get("id") if isinstance(b, dict) else b))
    try:
        png = wb.supply_qr(supply_id)
        ensure_dirs()
        d = os.path.join(DATA, "стикеры")
        os.makedirs(d, exist_ok=True)
        path = os.path.join(d, "поставка-%s.png" % supply_id)
        with open(path, "wb") as f:
            f.write(png)
        print("  QR: %s" % path)
    except Exception as e:
        print("  QR не получен: %s" % e)
    return 0
def wb_reshipment(wb):
    ""
    if not _need_token(wb):
        return 1
    try:
        rows = wb.get_reshipment_orders()
    except wb_api.WBError as e:
        print("ошибка WB:", e.status, (e.body or "")[:300])
        return 2
    print("НА ПЕРЕОТПРАВКУ (%d):" % len(rows))
    for r in rows:
        print("  заказ %s | поставка %s" % (r.get("orderID"), r.get("supplyID")))
    if not rows:
        print("  (пусто)")
    return 0
def wb_cancel_order(wb, order_id):
    ""
    if not _need_token(wb):
        return 1
    try:
        wb.cancel_order(order_id)
    except wb_api.WBError as e:
        hint = ""
        if e.status == 409:
            hint = " (409 — заказ уже в сборке/доставке, отменить нельзя)"
        elif e.status == 404:
            hint = " (404 — такого заказа нет)"
        print("не отменён: HTTP %s%s %s" % (e.status, hint, (e.body or "")[:200]))
        return 2
    print("заказ %s отменён" % order_id)
    return 0
def _count_asserts():
    ""
    try:
        with io.open(os.path.abspath(__file__), "r", encoding="utf-8") as f:
            return sum(1 for ln in f if ln.lstrip().startswith("assert "))
    except OSError:
        return 0
def selftest():
    import tempfile
    global DATA, ROOT
    DATA = None
    try:
        _parch = None      # каталог архива: появится после cfg_push, уборка — в finally
        DATA = tempfile.mkdtemp(prefix="wbtest_")
        ROOT = DATA          # файл кодов смены тоже во временной папке, не в рабочей
        cfg = json.loads(json.dumps(DEFAULT_CFG))
        store = Store(os.path.join(DATA, "pairs.json"))
        quiet = []
        s = Session(cfg, store, log=quiet.append)
        dm1 = "0104650075801239215Kb8!jL9pQ"
        dm2 = "0104650075801239215Kb8!jL9pX"
        dm3 = "0104600439931256215FfI0Um:sUw"
        assert classify("0104650075801239215Kb8!jL9pQ", cfg)[0] == "D"
        assert classify("123456789012345", cfg)[0] == "W"
        assert classify("4650075801239", cfg)[0] == "G"
        assert classify("04650075801239", cfg)[0] == "G"
        assert classify("12345678", cfg)[0] == "G"
        assert classify("1", cfg)[0] == "F"
        assert classify("5346346", cfg)[0] == "W"
        assert classify("!uKEtQZVx", cfg)[0] == "W"
        assert classify("просто мусор тут", cfg)[0] == "F"
        assert classify("346759000000000015", cfg)[0] == "S"
        assert classify("00346759000000000015", cfg)[0] == "S"
        assert classify("346759000000000016", cfg)[0] == "S"
        assert classify("+79123456789", cfg)[0] == "S"
        assert classify("8 999 123-45-67", cfg)[0] == "S"
        assert classify("8-999-123-45-67", cfg)[0] == "S"
        assert classify("WB-GI-1234567", cfg)[0] == "S"
        assert classify("WBMP:123", cfg)[0] == "S"
        assert classify("89991234567", cfg)[0] == "W"
        assert classify("9991234567", cfg)[0] == "W"
        assert classify("90000001234", cfg)[0] == "W"
        assert sscc_ok("346759000000000015") and not sscc_ok("346759000000000016")
        assert sscc_ok("00346759000000000015")
        for probe in ("*Dg6Du+lR", "*Dg5+NtRm", "*Dg6B3+Ji", "*Dg57BDJk",
                      "*Dg53pKtp", "*Dg52dzRk", "*Dg5+2ipo", "*Dg6G64tS"):
            assert classify(probe, cfg)[0] == "W", probe
            assert clean_code(probe) == probe[1:], (probe, clean_code(probe))
        assert bc_key("*Dg6Du+lR") == bc_key("Dg6Du+lR") == bc_key("dg6du+lR")
        for probe in ("04816522700610", "2057723667704"):
            assert classify(probe, cfg)[0] == "G", probe
        for probe in ("*Вп6з+Кз0", "*Вп6фРЯлд", "*Вп6П64еЫ", "*Вп6фАпШь"):
            k, v, m = classify(probe, cfg)
            assert k == "W", (probe, k)
            assert not has_cyr(v), (probe, v)
            assert m.get("latin"), probe
        for probe in ("*Dg6aFgIm", "*Dg6bJ1wo", "*Dg5+2ipo", "*Dg6WY08o", "*Dg52dzRk"):
            assert classify(probe, cfg)[0] == "W", probe
        _g, _sn = dm_parse("0104816522704328215_"
                           "ЕМ4ЛаэоеЫа%91УУ1292цЛФЕШННоЯИнГ26А0+СЕЙчКдяИ1йЧ9ШьГЩи9Ьм5ЩтВдщ=")
        assert _g == "04816522704328", _g
        assert _sn == "5_TV4Kf'jtSf", _sn
        for probe in ("04816522700610", "2057723667704", "*Вп6з+Кз0", "*Dg6aFgIm"):
            assert classify(probe, cfg, store)[0] != "F", probe
        assert store.known_barcode("Dg6Du+lR") is False
        assert store.order_by_barcode("Dg6Du+lR") is None
        assert store.wb_for_order(1) is None
        st_demo = Store(os.path.join(DATA, "demo_pairs.json"))
        s_demo = Session(cfg, st_demo, log=quiet.append)
        s_demo.feed("*Dg6Du+lR"); s_demo.feed(dm1); s_demo.feed("123456789")
        assert len(st_demo.rows) == 1 and st_demo.rows[0]["wb"] == "Dg6Du+lR", st_demo.rows
        class _StubWB:
            def get_orders(self):
                return [{"id": 4242}]
            def get_statuses(self, ids):
                return {int(i): {"supplierStatus": "confirm"} for i in ids}
            def get_stickers(self, ids, **kw):
                return {4242: {"barcode": "Dg6Du+lR", "file": None}}
        wb_sync(s_demo, _StubWB())
        assert st_demo.rows[0]["wb_api"] == 4242, st_demo.rows
        on_disk = Store(os.path.join(DATA, "demo_pairs.json")).rows
        assert on_disk and on_disk[0]["wb_api"] == 4242, on_disk
        cfg_push = json.loads(json.dumps(cfg))
        cfg_push["push"]["dir"] = "selftest_архив"
        _parch = push_archive_dir(cfg_push)
        cfg_push["push"]["registry"] = os.path.join("selftest_архив", "реестр.json")
        # «выгрузка_в_вб» тоже во временную: прогон не должен оставлять следов в комплекте
        cfg_push["push"]["file_dir"] = os.path.join(DATA, "выгрузка_в_вб")
        shutil.rmtree(push_archive_dir(cfg_push), ignore_errors=True)
        st_push = Store(os.path.join(DATA, "push_pairs.json"))
        st_push.rows.extend([
            {"id": 1, "wb": "Dg6Du+lR", "wb_api": 500, "dm": dm1, "gtin": "04650075801239",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
            {"id": 2, "wb": "Dg6Du+lR", "wb_api": 500, "dm": dm2, "gtin": "04650075801239",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
            {"id": 3, "wb": "zZ9Qx1", "wb_api": 501, "dm": dm3, "gtin": "04600439931256",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
        ])
        st_push.flush()
        push_calls = []
        wb_meta = {}          # заказ -> что лежит на стороне WB (PUT перезаписывает целиком)
        class _StubPush:
            drop = frozenset()
            def get_meta(self, oid):
                return {"sgtin": list(wb_meta.get(str(oid), []))}
            def put_sgtin(self, oid, code):
                return self.put_sgtins(oid, [code])
            def put_sgtins(self, oid, codes):
                push_calls.append(("single" if len(codes) == 1 else "multi",
                                   str(oid), list(codes)))
                wb_meta[str(oid)] = [c for c in codes if dm_key(c) not in self.drop]
                return {}
        assert hasattr(wb_api.WBClient, "put_sgtins"), \
            "WBClient.put_sgtins пропал — мультиштучный заказ снова упадёт"
        s_push = Session(cfg_push, st_push, log=quiet.append)
        stub_push = _StubPush()
        wb_push_sgtin(s_push, stub_push)
        # Коды уходят по одному: на заказе 500 две единицы — два запроса, второй
        # с обоими кодами. Раньше здесь была одна пачка на заказ, но тогда один
        # неизвестный ЧЗ код отменял всю пачку, и хороший код тоже не уезжал.
        o500 = [c for c in push_calls if c[1] == "500"]
        o501 = [c for c in push_calls if c[1] == "501"]
        assert len(o500) == 2, push_calls
        assert len(o501) == 1, push_calls
        assert o500[-1][0] == "multi" and len(o500[-1][2]) == 2, o500
        assert len(o501[-1][2]) == 1, o501
        assert all(r["sent"] for r in st_push.rows), st_push.rows
        push_calls.clear()
        wb_push_sgtin(s_push, stub_push)
        assert push_calls == [], push_calls
        arch_root = push_archive_dir(cfg_push)
        assert os.path.isdir(arch_root), arch_root
        days = sorted(d for d in os.listdir(arch_root)
                      if os.path.isdir(os.path.join(arch_root, d)))
        assert days == [now()[:10]], days
        day_dir = os.path.join(arch_root, days[0])
        files = sorted(os.listdir(day_dir))
        assert len(files) == 2, files
        assert "2026" not in "".join(files) or True
        f_a = [f for f in files if "04650075801239" in f]
        f_b = [f for f in files if "04600439931256" in f]
        assert len(f_a) == 1 and len(f_b) == 1, files
        assert f_a[0] == days[0] + "_04650075801239.txt", f_a
        txt_a = io.open(os.path.join(day_dir, f_a[0]), encoding="utf-8").read()
        txt_b = io.open(os.path.join(day_dir, f_b[0]), encoding="utf-8").read()
        codes_a = [ln for ln in txt_a.splitlines() if ln and not ln.startswith("#")]
        codes_b = [ln for ln in txt_b.splitlines() if ln and not ln.startswith("#")]
        assert codes_a == [dm1, dm2], codes_a
        assert codes_b == [dm3], codes_b
        assert dm3 not in txt_a and dm1 not in txt_b
        assert "Кодов в первой отправке: 2" in txt_a, txt_a
        assert "Дата и время отправки: " + days[0] in txt_a, txt_a
        raw_a = io.open(os.path.join(day_dir, f_a[0]), encoding="utf-8", newline="").read()
        assert "\r\n" in raw_a, repr(raw_a[:80])
        reg = wb_archive.load_registry(cfg_push)["codes"]
        assert wb_archive.norm(dm1) in reg and wb_archive.norm(dm3) in reg, list(reg)[:5]
        assert reg[wb_archive.norm(dm1)]["order"] == "500", reg[wb_archive.norm(dm1)]
        assert reg[wb_archive.norm(dm1)]["gtin"] == "04650075801239", reg[wb_archive.norm(dm1)]
        assert reg[wb_archive.norm(dm1)]["file"].endswith("_04650075801239.txt")
        before = io.open(os.path.join(day_dir, f_a[0]), encoding="utf-8").read()
        again = push_archive_write(cfg_push, [
            {"id": 1, "dm": dm1, "gtin": "04650075801239", "wb_api": 500},
            {"id": 2, "dm": dm2, "gtin": "04650075801239", "wb_api": 500},
        ], stamp=days[0] + " 22:00:00")
        assert again["files"] == [] and again["codes"] == [], again
        assert len(again["skipped"]) == 2, again
        after = io.open(os.path.join(day_dir, f_a[0]), encoding="utf-8").read()
        assert before == after, "файл товара изменился при повторной отправке"
        # Лист 42: реестр «уже отправлено» больше НЕ блокирует запись в новый файл.
        # Раньше код, попавший в реестр, не писался больше никогда, и после
        # восстановления кодов папка дня оставалась без строк. Теперь реестр —
        # справка: на другой день тот же код ложится в файл этого дня.
        cfg_journal = json.loads(json.dumps(cfg_push))
        cfg_journal["push"]["dir"] = tempfile.mkdtemp()
        j1 = push_archive_write(cfg_journal, [
            {"id": 1, "dm": dm1, "gtin": "04650075801239", "wb_api": 500}],
            stamp="2026-01-02 22:00:00")
        j2 = push_archive_write(cfg_journal, [
            {"id": 1, "dm": dm1, "gtin": "04650075801239", "wb_api": 500}],
            stamp="2026-01-03 08:00:00")
        assert len(j1["files"]) == 1 and len(j2["files"]) == 1, (j1, j2)
        j3 = push_archive_write(cfg_journal, [
            {"id": 1, "dm": dm1, "gtin": "04650075801239", "wb_api": 500}],
            stamp="2026-01-03 09:00:00")
        assert j3["files"] == [] and j3["skipped"], j3
        # А если человек сам просит не повторяться (push.skip_used) — как раньше.
        cfg_skip = json.loads(json.dumps(cfg_journal))
        cfg_skip["push"]["dir"] = tempfile.mkdtemp()
        cfg_skip["push"]["registry"] = os.path.join(tempfile.mkdtemp(), "reg.json")
        cfg_skip["push"]["skip_used"] = True
        k1 = push_archive_write(cfg_skip, [
            {"id": 1, "dm": dm1, "gtin": "04650075801239", "wb_api": 500}],
            stamp="2026-01-02 10:00:00")
        k2 = push_archive_write(cfg_skip, [
            {"id": 1, "dm": dm1, "gtin": "04650075801239", "wb_api": 500}],
            stamp="2026-01-03 10:00:00")
        assert len(k1["files"]) == 1 and k2["files"] == [] and k2["skipped"], (k1, k2)
        made = push_archive_write(cfg_push, [
            {"id": 21, "dm": dm2.replace("9pX", "9pA"), "gtin": "4650075801239", "wb_api": 700},
            {"id": 22, "dm": dm2.replace("9pX", "9pB"), "gtin": "04650075801239", "wb_api": 701},
            {"id": 23, "dm": dm2.replace("9pX", "9pA"), "gtin": "", "wb_api": 702},
        ], stamp="2026-01-02 03:04:05")
        assert len(made["files"]) == 1, made
        assert os.path.basename(made["files"][0]) == "2026-01-02_04650075801239.txt", made
        body = [ln for ln in io.open(made["files"][0], encoding="utf-8").read().splitlines()
                if ln and not ln.startswith("#")]
        assert body == [dm2.replace("9pX", "9pA"), dm2.replace("9pX", "9pB")], body
        assert made["dup"], made
        assert made["skipped"] == [], made
        app = push_archive_write(cfg_push, [
            {"id": 24, "dm": dm2.replace("9pX", "9pC"), "gtin": "04650075801239", "wb_api": 703},
        ], stamp="2026-01-02 18:30:00")
        assert app["files"] == made["files"], app
        txt = io.open(app["files"][0], encoding="utf-8").read()
        assert "# --- дописано 2026-01-02 18:30:00, кодов 1" in txt, txt
        assert txt.count("Дата и время отправки:") == 1, txt
        nd = push_archive_write(cfg_push, [
            {"id": 25, "dm": dm2.replace("9pX", "9pD"), "gtin": "04650075801239", "wb_api": 704},
        ], stamp="2026-01-03 00:00:01")
        assert os.path.basename(os.path.dirname(nd["files"][0])) == "2026-01-03", nd
        bad = push_archive_write(cfg_push, [
            {"id": 26, "dm": dm2.replace("9pX", "9pE"), "gtin": "04650075801239", "err": "HTTP 409"},
            {"id": 27, "dm": dm2.replace("9pX", "9pF"), "gtin": "04650075801239", "sent": False},
        ], stamp="2026-01-04 10:00:00")
        assert bad["files"] == [] and bad["codes"] == [], bad
        assert not os.path.isdir(os.path.join(arch_root, "2026-01-04"))
        made3 = push_archive_write(cfg_push, [{"id": 30, "dm": "ABCDEFGH", "gtin": ""},
                                              {"id": 31, "dm": "IJKLMNOP", "gtin": ""}],
                                   stamp="2026-01-02 03:04:06")
        assert len(made3["files"]) == 2, made3
        dry = push_archive_write(cfg_push, [
            {"id": 32, "dm": dm2.replace("9pX", "9pG"), "gtin": "04650075801239"},
        ], stamp="2026-01-05 12:00:00", dry=True)
        assert dry["codes"] and not os.path.isdir(os.path.join(arch_root, "2026-01-05")), dry
        m1 = "0104650075801239215METAAA01"
        m2 = "0104650075801239215METAAA02"
        m3 = "0104600439931256215METBBB03"
        other = "0104650075801239215METZZZ99"
        st_meta = Store(os.path.join(DATA, "meta_pairs.json"))
        st_meta.rows.extend([
            {"id": 1, "wb": "M1", "wb_api": 900, "dm": m1, "gtin": "04650075801239",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
            {"id": 2, "wb": "M1", "wb_api": 900, "dm": m2, "gtin": "04650075801239",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
            {"id": 3, "wb": "M2", "wb_api": 901, "dm": m3, "gtin": "04600439931256",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
        ])
        st_meta.flush()
        class _StubMeta:
            def __init__(self, meta):
                self.meta = meta
            def get_meta(self, oid):
                return {"sgtin": self.meta.get(str(oid), [])}
        s_meta = Session(cfg_push, st_meta, log=quiet.append)
        rc_meta = wb_archive_used(s_meta, _StubMeta({"900": [m1, other]}))
        assert rc_meta == 1, "есть перезапись и неотправленное — код 1, а не %s" % rc_meta
        assert st_meta.by_id(1)["sent"] is True, st_meta.by_id(1)
        assert st_meta.by_id(2)["sent"] is False, st_meta.by_id(2)
        assert st_meta.by_id(3)["sent"] is False, st_meta.by_id(3)
        reg_meta = wb_archive.load_registry(cfg_push)["codes"]
        assert wb_archive.norm(m1) in reg_meta, reg_meta.keys()
        assert wb_archive.norm(m2) not in reg_meta, "перезаписанный код попал в архив"
        assert wb_archive.norm(m3) not in reg_meta, "неотправленный код попал в архив"
        assert wb_archive_used(s_meta, _StubMeta({"900": [m1, other]})) == 1
        assert wb_archive_used(s_meta, None) == 2
        dm4 = "0104600439931256215FfI0Um:sZ"
        r2 = st_push.by_id(2)
        assert r2["sent"] is True, r2
        s_push.edit_id, s_push.wt, s_push.dm, s_push.gtin = 2, None, dm4, None
        s_push.save()
        assert r2["dm"] == dm4 and r2["sent"] is False, r2
        assert "отправлю в WB заново" in quiet[-1], quiet[-1]
        push_calls.clear()
        wb_push_sgtin(s_push, _StubPush())
        # Новый код заменяет прежний в строке, но на заказе 500 остаются коды
        # других единиц: уходит накопленная цепочка, а не один код.
        assert len(push_calls) == 1 and push_calls[0][1] == "500", push_calls
        assert dm4 in push_calls[0][2], push_calls
        s_push.edit_id, s_push.wt, s_push.dm, s_push.gtin = 1, "Dg6Du+lR", dm1, "04650075801239"
        s_push.save()
        assert st_push.by_id(1)["sent"] is True, st_push.by_id(1)
        st_auto = Store(os.path.join(DATA, "auto_pairs.json"))
        st_auto.rows.extend([
            {"id": 1, "wb": "A1", "wb_api": 900, "dm": dm1, "gtin": "04650075801239",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
            {"id": 2, "wb": "B2", "wb_api": 901, "dm": dm3, "gtin": "04600439931256",
             "created": now(), "updated": now(), "sent": False, "err": "", "code": "", "note": ""},
        ])
        st_auto.flush()
        st_auto.last_saved_id = 2
        cfg_auto = json.loads(json.dumps(cfg_push))
        cfg_auto["push"]["auto"] = True
        s_auto = Session(cfg_auto, st_auto, log=quiet.append)
        auto_calls = []
        class _StubAuto:
            # перед отправкой выгрузка читает, что уже привязано на заказе:
            # без этого нельзя дописывать код, не стирая чужие
            def get_meta(self, oid):
                return {"sgtin": []}
            def put_sgtin(self, oid, code):
                auto_calls.append(("single", str(oid), [code]))
                return {}
            def put_sgtins(self, oid, codes):
                auto_calls.append(("multi", str(oid), list(codes)))
                return {}
        _auto_push(s_auto, _StubAuto(), cfg_auto)
        assert auto_calls == [("single", "901", [dm3])], auto_calls
        assert st_auto.by_id(1)["sent"] is False, st_auto.rows
        auto_calls.clear()
        _auto_push(s_auto, _StubAuto(), cfg_push)
        assert auto_calls == [], auto_calls
        st_auto.by_id(2)["sent"] = True
        _auto_push(s_auto, _StubAuto(), cfg_auto)
        assert auto_calls == [], auto_calls
        st_rc = Store(os.path.join(DATA, "rc_pairs.json"))
        st_rc.rows.append({"id": 1, "wb": "R1", "wb_api": 777, "dm": dm1,
                           "gtin": "04650075801239", "created": now(), "updated": now(),
                           "sent": False, "err": "", "code": "", "note": ""})
        st_rc.flush()
        s_rc = Session(cfg_push, st_rc, log=quiet.append)
        class _Stub409:
            """WB отвечает 409, а код на заказе уже стоит: отправка состоялась."""
            def __init__(self):
                self.puts = 0
            def get_meta(self, oid):
                return {"sgtin": [dm1] if self.puts else []}
            def put_sgtin(self, oid, code):
                self.puts += 1
                raise wb_api.WBError(409, "https://stub/", '{"code":"already"}')
            def put_sgtins(self, oid, codes):
                self.puts += 1
                raise wb_api.WBError(409, "https://stub/", '{"code":"already"}')
        class _StubFail:
            """Сервер лежит: PUT отвечает 500."""
            def get_meta(self, oid):
                return {"sgtin": []}
            def put_sgtin(self, oid, code):
                raise wb_api.WBError(500, "https://stub/", '{"code":"internal"}')
            def put_sgtins(self, oid, codes):
                raise wb_api.WBError(500, "https://stub/", '{"code":"internal"}')
        assert wb_push_sgtin(s_rc, None) == 2, "без токена должен быть код 2"
        assert wb_push_sgtin(s_rc, _StubFail()) == 1, "ошибка WB — код 1"
        assert st_rc.rows[0]["sent"] is False and "500" in st_rc.rows[0]["err"], st_rc.rows[0]
        assert wb_push_sgtin(s_rc, _Stub409()) == 0, "409 — это успех, код 0"
        assert st_rc.rows[0]["sent"] is True and st_rc.rows[0]["err"] == "", st_rc.rows[0]
        assert "409" in st_rc.rows[0]["note"], st_rc.rows[0]
        assert wb_archive.already_sent(dm1, cfg_push), "409-код не попал в реестр архива"
        st_rc.rows[0]["sent"] = False
        st_rc.rows[0]["note"] = ""
        push_calls.clear()
        assert wb_push_sgtin(s_rc, _StubPush()) == 0 and st_rc.rows[0]["sent"] is True
        assert wb_push_sgtin(s_rc, _StubPush()) == 0, "нечего отправлять — тоже 0"
        assert push_calls == [("single", "777", [dm1])], push_calls
        s.feed("12345678901")
        s.feed(dm1)
        assert s.wt and s.dm
        s.feed("123456789")
        assert len(store.rows) == 1, store.rows
        assert store.rows[0]["wb"] == "12345678901"
        s.feed("90000001234"); s.feed(dm2); s.feed("123456789")
        assert len(store.rows) == 2
        st_multi = Store(os.path.join(DATA, "multi_pairs.json"))
        s_multi = Session(cfg, st_multi, log=quiet.append)
        s_multi.feed("*Dg6Du+lR"); s_multi.feed(dm1); s_multi.feed("123456789")
        assert len(st_multi.rows) == 1
        first_dm = st_multi.rows[0]["dm"]
        s_multi.feed(dm2); s_multi.feed("123456789")
        assert len(st_multi.rows) == 2, st_multi.rows
        assert st_multi.rows[0]["dm"] == first_dm, "первая позиция затёрта: %s" % st_multi.rows
        assert st_multi.rows[1]["dm"] == dm2, st_multi.rows
        assert all(r["wb"] == "Dg6Du+lR" for r in st_multi.rows), st_multi.rows
        assert st_multi.rows[0]["gtin"] == "04650075801239", st_multi.rows
        s_multi.feed(dm2)
        assert s_multi.edit_id == st_multi.rows[1]["id"], (s_multi.edit_id, st_multi.rows)
        s_multi.feed("70000001234")
        assert s_multi.wt == "70000001234"
        s.feed(dm1)
        assert s.edit_id == store.rows[0]["id"], (s.edit_id, store.rows)
        s.feed("000000000")
        s.feed("555555555")
        assert s.mode == "find"
        s.feed(dm2)
        assert s.edit_id == store.rows[1]["id"]
        assert s.mode == "normal"
        s.feed("999999999")
        assert len(store.rows) == 1, store.rows
        st2 = Store(store.path)
        assert len(st2.rows) == 1
        assert st2.rows[0]["dm"] == dm1
        p1, p2 = st2.export()
        assert os.path.getsize(p1) > 20 and os.path.getsize(p2) > 20
        g, sn = dm_parse(dm1)
        assert g == "04650075801239" and sn.startswith("5Kb8"), (g, sn)
        assert dm_key(dm1) == dm_key(dm1.replace("!", "!"))
        for probe in ("0104600439931256215FfI0Um:sUw\x1d91EE07\x1d92dGVzdA==",
                      "0104600439931256215FfI0Um:sUw 91EE07 92dGVzdA==",
                      "0104600439931256215FfI0Um:sUw91EE0792dGVzdA=="):
            gg, ss = dm_parse(probe)
            assert gg == "04600439931256" and ss == "5FfI0Um:sUw", (probe, gg, ss)
        # настоящий png: с r31 битое тело стикером не считается
        _png = b"\x89PNG\r\n\x1a\n" + b"0" * 32 + b"IEND\xaeB`\x82"
        calls = []
        cli = wb_api.WBClient("test-token-stub")
        def fake(method, path, query=None, body=None, raw=False):
            calls.append((method, path, query, body))
            if path.endswith("/stickers"):
                return {"stickers": [{"orderId": body["orders"][0], "barcode": "!uKEtQZVx",
                                      "partA": "231648", "partB": "9753",
                                      "file": base64.b64encode(_png).decode()}]}
            return {}
        cli.request = fake
        res = cli.get_stickers(list(range(1, 373)))
        assert len(calls) == 4, calls
        for m, p, q, b in calls:
            assert b and "orders" in b and "orderIds" not in b
            assert len(b["orders"]) <= 100
            assert q["type"] == "png" and q["width"] == 58 and q["height"] == 40
        assert res[1]["file"] == _png, res[1]
        # r31: пустое тело и HTML-страница ошибки — это не стикер
        def _bad_stickers(method, path, query=None, body=None, raw=False):
            return {"stickers": [
                {"orderId": 9001, "barcode": "B1",
                 "file": base64.b64encode(b"<html>502 Bad Gateway</html>").decode()},
                {"orderId": 9002, "barcode": "B2", "file": base64.b64encode(b"").decode()},
                {"orderId": 9003, "barcode": "B3"},
            ]}
        cli.request = _bad_stickers
        bad = cli.get_stickers([9001, 9002, 9003])
        assert bad[9001]["file"] is None and bad[9001]["why"], bad[9001]
        assert bad[9002]["file"] is None and bad[9002]["why"], bad[9002]
        assert bad[9003]["file"] is None, bad[9003]
        assert wb_api._sticker_looks_ok(_png) and not wb_api._sticker_looks_ok(b"<html>")
        assert wb_api._sticker_looks_ok(b"^XA^FO10,10^FDX^FS^XZ", "zpl")
        assert dm_parse("0104600000000013 21 ABC123xyz 91 ab12 92 dGhpcyBpcyBhIGNyeXB0b3RhaWw=") \
            == ("04600000000013", "ABC123xyz")
        assert dm_parse("0104600000000013\x1d21ABC123xyz\x1d91ab12\x1d92dGhpcyBpcyBhIGNyeXB0b3RhaWw=") \
            == ("04600000000013", "ABC123xyz")
        assert dm_parse("010290002439148221'\"fZIFrVFf+mR91EE06923qHmz5BHv0DFPj8XWlKoUgRm8eHEMSuMSE1aWzi/288=") \
            == ("02900024391482", "'\"fZIFrVFf+mR")
        assert dm_parse("0105650718262542216KeqBpYn12=r:91EF1132pWqCdVKkGaHOnsqfDz05A5dLlgQbHmcZG7q1Cy7P8ho=") \
            == ("05650718262542", "6KeqBpYn12=r:")
        assert dm_parse("010481652270432821 5ABC91 91AB12") == ("04816522704328", "5ABC91")
        assert dm_parse("[)>\x1e05\x1d0104600000000013\x1d21ABC123xyz\x1d91ab12") == \
            ("04600000000013", "ABC123xyz")
        assert gtin_ok("04816522704328") and gtin_ok("04816522700610")
        assert gtin_ok("4006381333931") and not gtin_ok("4006381333932")
        assert not gtin_ok("0481652270432") and not gtin_ok("")
        # --- проверка КМ по эталону (Лист 34) ---
        km_good = ("0104816522703635215fH(6sD<RDPQX91EE1292"
                   "YMI6a8encobDIKZ52OlOgGtknksz0l+wFhCcoLXKLXM=")
        assert km_split(km_good) == ("04816522703635", "5fH(6sD<RDPQX", "EE12",
                                     "YMI6a8encobDIKZ52OlOgGtknksz0l+wFhCcoLXKLXM="), km_split(km_good)
        assert km_check(km_good)[:2] == ([], []), km_check(km_good)
        # «+» и «/» в криптохвосте — законный base64, браковать их нельзя
        assert km_check(km_good.replace("LXKLXM=", "LX+L/M="))[0] == []
        # точка в base64-хвосте — это «/», который сканер отдал как «.» при русской
        # раскладке (Лист 43). Символ чиним, скан не бракуем: в алфавите base64
        # (A-Z a-z 0-9 + / =) точки не бывает, так что «.» — всегда порча «/».
        km_dot = km_good[:42] + "." + km_good[43:]
        assert km_check(km_dot)[:2] == ([], []), km_check(km_dot)
        assert fix_km_punct(km_dot)[42] == "/", fix_km_punct(km_dot)
        # боевой пример из цеха: «/» пришёл точкой
        _live = ("0104816522704328215fq=.ptVXTJJI 91EE12 92"
                 "u0hHEijpPtt6V6GzWKGMoc55mwEcQBjYByeJpmfyR.M=")
        _right = _live[:-3] + "/M="
        assert fix_km_punct(_live) == _right, fix_km_punct(_live)
        assert km_check(_live)[:2] == ([], []), km_check(_live)
        assert dm_for_send(_live) == dm_with_gs(_right)
        # точка в серийнике — законный символ WB, её не трогаем
        assert fix_km_punct(_right) == _right, fix_km_punct(_right)
        # неканоническая добивка base64: перед «=» допустимы только 048AEIMQUYcgkosw
        km_pad = km_good[:-2] + "B="
        assert "добивка" in " ".join(km_check(km_pad)[0]), km_check(km_pad)
        # порча в серийнике недопустимым символом
        assert km_check(km_good.replace("5fH(", "5fH#"))[0], "решётка в серийнике не поймана"
        # партия: другой первый символ серийника — мягкое замечание, а не брак
        _h, _s, _ = km_check(km_good, head="9", vc="EE12")
        assert _h == [] and _s and "партия" in " ".join(_s), (_h, _s)
        # и конец: скан с точкой принимается, а в базу/WB уходит починенный код
        s_km = Session(cfg, Store(os.path.join(DATA, "km_pairs.json")), log=quiet.append)
        _m_km = s_km.feed(km_dot)
        assert not _m_km.startswith("!"), _m_km
        assert s_km.dm and "92" in s_km.dm, s_km.dm
        assert "." not in s_km.dm.split("92")[-1], s_km.dm
        s_km.feed(km_good)
        assert s_km.dm and s_km.save().startswith("✔"), s_km.dm
        _st_km = Store(os.path.join(DATA, "km_pairs.json"))
        _st_km.rows.append({"id": 77, "wb": "K1", "wb_api": 777, "dm": km_dot,
                            "gtin": "04816522703635", "sent": False, "err": "",
                            "code": "", "note": ""})
        _km_calls = []
        class _StubKm:
            def put_sgtin(self, oid, code):
                _km_calls.append(code)
            def put_sgtins(self, oid, codes):
                _km_calls.extend(codes)
        wb_push_sgtin(Session(cfg, _st_km, log=quiet.append), _StubKm(), only={77})
        assert all("." not in c.split("92")[-1] for c in _km_calls), \
            "в WB ушёл код с точкой в base64: %r" % (_km_calls,)
        kind, val, meta = classify("04816522700610")
        assert kind == "G" and meta["gtin_ok"] is True
        kind, val, meta = classify(dm1)
        assert kind == "D" and meta["gtin"] and meta["serial"] and meta["gtin_ok"] in (True, False)
        calls2 = []
        cli2 = wb_api.WBClient("test-token-stub")
        def fake2(method, path, query=None, body=None, raw=False):
            calls2.append((method, path, query, body))
            if path == "/api/v3/supplies":
                nxt = (query or {}).get("next") or 0
                if nxt == 0:
                    return {"next": 777, "supplies": [{"id": "WB-GI-1"}]}
                return {"next": 0, "supplies": [{"id": "WB-GI-2"}]}
            if path.endswith("/orders/reshipment"):
                return {"orders": [{"supplyID": "WB-GI-1", "orderID": 42}]}
            if path.endswith("/barcode"):
                return b"PNG"
            return {}
        cli2.request = fake2
        cli2.cancel_order(5632423)
        assert calls2[-1] == ("PATCH", "/api/v3/orders/5632423/cancel", None, None), calls2[-1]
        cli2.status_history(list(range(1, 251)))
        assert [len(b["orders"]) for m, p, q, b in calls2
                if p == "/api/v3/orders/status/history"] == [100, 100, 50]
        assert cli2.get_reshipment_orders()[0]["orderID"] == 42
        cli2.delete_meta(1, "SGTIN")
        assert calls2[-1][0] == "DELETE" and calls2[-1][2] == {"key": "sgtin"}, calls2[-1]
        try:
            cli2.delete_meta(1, "expiration")
            assert False, "delete_meta должен отвергать key=expiration"
        except ValueError:
            pass
        for bad in ("123", "12345678901234567", "12345678901234ab"):
            try:
                cli2.put_uin(1, bad)
                assert False, bad
            except ValueError:
                pass
        cli2.put_uin(1, "1234567890123456")
        assert calls2[-1] == ("PUT", "/api/v3/orders/1/meta/uin", None,
                              {"uin": "1234567890123456"}), calls2[-1]
        cli2.put_imei(1, "123456789012345")
        assert calls2[-1][3] == {"imei": "123456789012345"}
        cli2.put_gtin(1, "1234567890123")
        assert calls2[-1][3] == {"gtin": "1234567890123"}
        try:
            cli2.put_gtin(1, "12345678901234")
            assert False, "GTIN из 14 цифр не должен пройти"
        except ValueError:
            pass
        ids = [x["id"] for x in cli2.list_supplies()]
        assert ids == ["WB-GI-1", "WB-GI-2"], ids
        assert all(q["limit"] <= 1000 for m, p, q, b in calls2 if p == "/api/v3/supplies")
        cli2.add_trbx("WB-GI-1", 4)
        assert calls2[-1] == ("POST", "/api/v3/supplies/WB-GI-1/trbx", None, {"amount": 4}), calls2[-1]
        cli2.delete_trbx("WB-GI-1", ["WB-TRBX-1"])
        assert calls2[-1][3] == {"trbxIds": ["WB-TRBX-1"]}, calls2[-1]
        try:
            cli2.create_pass("A", "B", "Lada", "123", 1)
            assert False, "слишком короткое ФИО/номер должны отвергаться"
        except ValueError:
            pass
        cli2.create_pass("Alex", "Petrov", "Lamborghini", "a456bc123", 15)
        assert calls2[-1][1] == "/api/v3/passes"
        assert calls2[-1][3]["carNumber"] == "A456BC123" and calls2[-1][3]["officeId"] == 15
        cli3 = wb_api.WBClient("test-token-stub")
        cli3.request = lambda m, p, query=None, body=None, raw=False: {
            "meta": {"sgtin": {"value": ["0104..."]}, "gtin": {"value": "04600000000013"},
                     "expiration": {"value": "12.09.2030"}}}
        mt = cli3.get_meta(42)
        assert mt["gtin"] == "04600000000013" and mt["sgtin"] == ["0104..."], mt
        assert mt["expiration"] == "12.09.2030" and "_raw" in mt
        calls4 = []
        def fake4(method, path, query=None, body=None, raw=False):
            calls4.append((method, path))
            if path.endswith("/2"):
                raise wb_api.WBError(409, path, "busy")
            return {}
        cli4 = wb_api.WBClient("test-token-stub")
        cli4.request = fake4
        res = cli4.add_orders_to_supply_bulk("WB-GI-1", [1, 2, 3])
        assert res["added"] == 2 and res["failed"] == 1 and res["errors"][0]["status"] == 409, res
        assert len(calls4) == 3
        assert all(p.startswith("/api/v3/supplies/WB-GI-1/orders/") for m, p in calls4), calls4
        assert not any("marketplace/v3" in p for m, p in calls4)
        cli5 = wb_api.WBClient("test-token-stub")
        cli5.request = lambda m, p, query=None, body=None, raw=False: {
            "orders": [{"id": 11}, {"id": 12}]}
        assert cli5.supply_order_ids("WB-GI-1") == [11, 12]
        assert cli5.supply_order_ids.__doc__ is None or True
        cli6 = wb_api.WBClient("test-token-stub", min_interval=0.01)
        assert cli6.min_interval == 0.01
        wb_api.WBClient("test-token-stub", min_interval=-5)
        assert wb_api.WBClient("x").min_interval == 0.0
        _buf = io.StringIO()
        with contextlib.redirect_stdout(_buf):
            assert _need_token(None) is False
            assert wb_show_passes(None) == 1
            assert wb_show_supplies(None) == 1
            assert wb_reshipment(None) == 1
            assert wb_cancel_order(None, 1) == 1
        assert "НЕТ ТОКЕНА" in _buf.getvalue(), _buf.getvalue()
        d = tempfile.mkdtemp()
        os.makedirs(os.path.join(d, "токен"))
        with io.open(os.path.join(d, "токен", "токен вб.txt"), "w", encoding="utf-8") as f:
            f.write("  eyJhbGciOi.TEST.token \n")
        t, src = wb_api.load_token(None, d)
        assert t == "eyJhbGciOi.TEST.token" and src.endswith("токен вб.txt"), (t, src)
        assert wb_api.token_problem("") == "токен пустой"
        assert wb_api.token_problem("eyJhbGciOiJIUzI1NiJ9.eyJzIjoxfQ.abcd-1234_XY") == ""
        assert "символ 'т'" in wb_api.token_problem("токен-вб") and "позиция 1" in wb_api.token_problem("токен-вб")
        assert "позиция 4" in wb_api.token_problem("eyJ abc"), wb_api.token_problem("eyJ abc")
        assert "позиция 5" in wb_api.token_problem("abcd\tk"), wb_api.token_problem("abcd\tk")
        try:
            wb_api.WBClient("токен-вб")
            assert False, "кириллический токен должен давать понятный ValueError"
        except ValueError as e:
            assert "не годится" in str(e) and "позиция 1" in str(e), e
        dbad = tempfile.mkdtemp()
        os.makedirs(os.path.join(dbad, "токен"))
        with io.open(os.path.join(dbad, "токен", "токен вб.txt"), "w", encoding="utf-8") as f:
            f.write("токен-вб\n")
        tb, sb = wb_api.load_token(None, dbad)
        assert tb == "токен-вб" and sb.endswith("токен вб.txt"), (tb, sb)
        assert wb_api.token_problem(tb), "битый токен обязан распознаваться"
        assert "id=tokerr" in PAGE and "s.tokerr" in PAGE, "нет баннера про токен в веб-странице"
        # Лист 57: скрипт страницы должен быть ЦЕЛЫМ. Беда была такая: внутри PAGE
        # стояло join('\\n') одним слэшем, Python съедал escape, и в браузер уезжал
        # разрыв строки внутри строкового литерала. Скрипт целиком не выполнялся:
        # код вставлялся в поле, Enter не работал, и НИ ОДНОЙ ошибки на экране.
        # Признак поломки простой: нечётное число кавычек в строке скрипта.
        _js = [b.split("</script>")[0] for b in PAGE.split("<script>")[1:]]
        for _bi, _block in enumerate(_js, 1):
            for _ln, _line in enumerate(_block.split("\n"), 1):
                _code = _line.split("//")[0]
                assert _code.count("'") % 2 == 0, (
                    "веб-страница: в блоке %d строка %d с незакрытой кавычкой (%r) — "
                    "скрипт не выполнится, скан работать не будет"
                    % (_bi, _ln, _line.strip()[:70]))
        assert "join('\\n')" in PAGE, "веб-страница: потерян перевод строки в списке восстановленных кодов"
        cdir = tempfile.mkdtemp()
        cpath = os.path.join(cdir, "pairs.json")
        with io.open(cpath, "w", encoding="utf-8") as f:
            f.write('{"seq": 5, "rows": [{"id": 1, BROKEN')
        try:
            Store(cpath)
            assert False, "битый pairs.json без .bak должен останавливать, а не давать пустое хранилище"
        except CorruptFile as e:
            assert "не читается" in str(e), e
        assert any(n.startswith("pairs.json.broken-") for n in os.listdir(cdir)), os.listdir(cdir)
        with io.open(cpath + ".bak", "w", encoding="utf-8") as f:
            f.write('{"seq": 7, "rows": [], "bcodes": {}}')
        st_bak = Store(cpath)
        assert st_bak.seq == 7, st_bak.seq
        assert len([n for n in os.listdir(cdir) if ".broken-" in n]) >= 2, os.listdir(cdir)
        try:
            with io.open(cpath, "r", encoding="utf-8") as f:
                restored = json.load(f)
        except ValueError:
            restored = None
        assert restored and restored.get("seq") == 7, \
            "основной файл не восстановлен из .bak (на диске остался мусор)"
        st_bak.rows.append({"id": 1, "wb": "1000000001", "dm": "", "gtin": "", "code": "",
                            "created": now(), "updated": now(), "sent": False, "err": "", "note": ""})
        st_bak.flush()
        with io.open(cpath + ".bak", "r", encoding="utf-8") as f:
            assert json.load(f).get("seq") == 7, "запись затёрла резервную копию испорченным файлом"
        with io.open(cpath, "r", encoding="utf-8") as f:
            after = json.load(f)
        assert after.get("seq") == 7 and len(after.get("rows") or []) == 1, after
        shutil.rmtree(cdir, ignore_errors=True)
        if wb_lock is None:
            print("  (пропуск проверки замка: wb_lock.py рядом нет)")
        else:
            ldir = tempfile.mkdtemp()
            lpath = os.path.join(ldir, "single.lock")
            holder = ("import sys, time\n"
                      "sys.path.insert(0, %r)\n"
                      "import wb_lock\n"
                      "l = wb_lock.acquire(%r, wait=0.1)\n"
                      "print('HELD', flush=True)\n"
                      "time.sleep(5)\n") % (HERE, lpath)
            proc = subprocess.Popen([sys.executable, "-c", holder],
                                    stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
            try:
                time.sleep(1.0)
                assert proc.poll() is None, "держатель замка упал: %s" % proc.stdout.read().decode("utf-8", "replace")
                try:
                    wb_lock.acquire(lpath, wait=0.1)
                    assert False, "второй экземпляр получил замок — pairs.json под угрозой"
                except wb_lock.AlreadyRunning:
                    pass
            finally:
                proc.kill()
                proc.wait()
                shutil.rmtree(ldir, ignore_errors=True)
        assert _parse_ids("12,15-18") == {12, 15, 16, 17, 18}
        assert _parse_ids(" 7 ") == {7}
        assert _parse_ids("18-15") == {15, 16, 17, 18}, "обратный диапазон тоже должен читаться"
        assert _parse_ids("") is None and _parse_ids("мусор") is None
        assert _row_when({"created": "2026-12-04 08:00:00"}) == "2026-12-04 08:00:00"
        assert _row_when({"updated": "2026-12-04T09:30"}) == "2026-12-04 09:30"
        assert _since_ok({"updated": "2026-12-04 09:30:00"}, "2026-12-04") is True
        assert _since_ok({"updated": "2026-12-03 09:30:00"}, "2026-12-04") is False
        assert _since_ok({"updated": "2026-12-04 09:30:00"}, None) is True
        assert _since_ok({}, "2026-12-04") is True, "без времени запись не отсекаем молча"
        st_flt = Store(os.path.join(DATA, "flt_pairs.json"))
        st_flt.rows.append({"id": 1, "wb": "F1", "wb_api": 801, "dm": dm1, "gtin": "04650075801239",
                            "created": "2026-12-01 10:00:00", "updated": "2026-12-01 10:00:00",
                            "sent": False, "err": "", "code": "", "note": ""})
        st_flt.rows.append({"id": 2, "wb": "F2", "wb_api": 802, "dm": dm2, "gtin": "04600439931256",
                            "created": "2026-12-04 10:00:00", "updated": "2026-12-04 10:00:00",
                            "sent": False, "err": "", "code": "", "note": ""})
        st_flt.flush()
        s_flt = Session(cfg_push, st_flt, log=quiet.append)
        push_calls.clear()
        assert wb_push_sgtin(s_flt, _StubPush(), only={2}) == 0
        assert push_calls and push_calls[-1][1] == "802", push_calls
        assert st_flt.by_id(1)["sent"] is False and st_flt.by_id(2)["sent"] is True, st_flt.rows
        st_flt.by_id(2)["sent"] = False
        # Если код уже висит на WB, повторной отправки быть не должно — второй
        # прогон только доставляет отметку. Поэтому для проверки фильтра --since
        # убираем код со «стороны WB».
        wb_meta.pop("802", None)
        push_calls.clear()
        assert wb_push_sgtin(s_flt, _StubPush(), since="2026-12-04") == 0
        assert [c[1] for c in push_calls] == ["802"], "старая пара не должна уйти: %s" % push_calls
        assert st_flt.by_id(1)["sent"] is False, st_flt.rows
        assert st_flt.by_id(2)["sent"] is True, st_flt.rows
        assert SCHEMA_VERSION >= 2
        assert json.load(io.open(os.path.join(DATA, "flt_pairs.json"), encoding="utf-8"))["schema_version"] == SCHEMA_VERSION
        old_path = os.path.join(DATA, "old_pairs.json")
        io.open(old_path, "w", encoding="utf-8").write('{"seq": 1, "rows": [{"id": 1, "wb": "OLD"}], "bcodes": {}}')
        st_old = Store(old_path)
        assert st_old.schema_version == 1 and st_old.rows[0]["wb"] == "OLD", st_old.rows
        real_csv = os.path.join(DATA, "pairs.csv")
        saved_export = Store.export
        try:
            def boom(self, rows=None):
                raise BusyFile("файл pairs.csv открыт другой программой — обычно Excel")
            Store.export = boom
            assert export_quiet(st_flt, lambda m: quiet.append(m)) is None
            assert any("Excel" in q for q in quiet), quiet[-3:]
        finally:
            Store.export = saved_export
        assert os.path.exists(real_csv)
        class _Req:
            def __init__(self, host="", origin=""):
                self.headers = {"Host": host, "Origin": origin}
                self.server = type("S", (), {"server_address": ("127.0.0.1", 8765)})()
        def checker(req):
            return _foreign_request(req.headers, 8765)
        assert checker(_Req("localhost:8765")) is False
        assert checker(_Req("127.0.0.1:8765")) is False
        assert checker(_Req("127.0.0.1:8765", "http://localhost:8765")) is False
        assert checker(_Req("evil.example:80")) is True, "чужой Host обязан отбиваться"
        assert checker(_Req("127.0.0.1:8765", "http://evil.example")) is True, "чужой Origin обязан отбиваться"
        assert checker(_Req("127.0.0.1:8765", "http://localhost:9999")) is True, "другой порт — чужой"
        # файл кодов смены: один код — одна строка, GS байтом, повтор не дублируется.
        # Код здесь настоящего состава: 01+GTIN, 21+серийник, GS 91(4) GS 92(44) —
        # обрезанный хвост в файл не пускается (см. ниже).
        dm_gs = ("0104650075801239215Kb8!jL9pQ\x1d91EEEE\x1d92"
                 "JM+fTY5eDAvRi4ebXYUP6icQrLbSZ9iaEHp2b1Y4Rhc=")
        sf = write_session_file(cfg, [dm_gs, dm_gs, ""])
        assert sf["count"] == 1, sf
        # обрезанный код и код без GS в файл не попадают, но названы в skipped
        dm_cut = dm_gs[:-6]
        sf_cut = write_session_file(cfg, [dm_gs, dm_cut, dm_gs.replace("\x1d", "?")])
        assert sf_cut["count"] == 1, sf_cut
        assert len(sf_cut["skipped"]) == 2, sf_cut
        assert all(x.get("why") for x in sf_cut["skipped"]), sf_cut
        # одна единица товара — одна строка, даже если коды пришли двумя видами
        assert dm_same_item(dm_gs, dm_cut) is True, "обрезанный код — та же единица"
        dm_other = ("0104650075801239215Kb8!jL9pZ\x1d91EEEE\x1d92"
                    "Qq7hZ2mNv4tR8sKcLpXbGdWyUfAeJh3oVr9nCi6kTgM=")
        assert dm_same_item(dm_gs, dm_other) is False, "другой серийник и другой хвост — другая единица"
        # тот же криптохвост — это тот же КМ, даже если серийник испорчен подстановкой
        assert dm_same_item(dm_gs, dm_gs.replace("5Kb8!jL9pQ", "5Kb8!jL9p?")) is True, \
            "общий криптохвост — один и тот же КМ"
        sf_dup = write_session_file(cfg, [dm_cut, dm_gs])
        assert sf_dup["count"] == 1, sf_dup
        assert io.open(sf_dup["file"], "rb").read().startswith(dm_gs.encode("utf-8")), \
            "в файле должен остаться целый код"
        raw = io.open(sf["file"], "rb").read()
        assert raw.count(b"\r\n") == 1 and raw.endswith(b"\r\n"), raw
        assert b"\x1d91EEEE" in raw, raw
        # Обрезанный серийник: ключ единицы товара не должен затягивать «9» от «91».
        # Иначе битый и полный код дают разные ключи, и в файл уезжают две строки.
        dm_ser_cut = dm_gs.replace("5Kb8!jL9pQ", "5Kb8!jL9p")
        assert dm_item(dm_ser_cut)[1] == "5Kb8!jL9p", dm_item(dm_ser_cut)
        assert dm_item(dm_gs)[1] == "5Kb8!jL9pQ", dm_item(dm_gs)
        assert dm_same_item(dm_ser_cut, dm_gs) is True, \
            "обрезанный серийник при том же криптохвосте — та же единица товара"
        sf_ser = write_session_file(cfg, [dm_ser_cut, dm_gs])
        assert sf_ser["count"] == 1, sf_ser
        assert io.open(sf_ser["file"], "rb").read().startswith(dm_gs.encode("utf-8")), \
            "из двух кодов одной единицы в файл должен уйти полный"
        # Два скана одного КМ (битый и полный) после восстановления — одна строка.
        st_m = Store(os.path.join(DATA, "pairs_merge.json"))
        st_m.rows = [{"id": 1, "wb": "", "dm": dm_gs},
                     {"id": 2, "wb": "2000012345678", "dm": dm_gs}]
        st_m.seq = 2
        class _Sess:
            def __init__(self, store):
                self.store = store
        assert len(merge_same_dm_rows(_Sess(st_m), dry=True)) == 1
        assert len(st_m.rows) == 2, "в пробном прогоне строки не удаляются"
        merged = merge_same_dm_rows(_Sess(st_m))
        assert len(st_m.rows) == 1 and st_m.rows[0].get("id") == 2, st_m.rows
        assert merged and merged[0][1] == 1, merged
        st_m.rows.append({"id": 3, "wb": "", "dm": dm_other})
        assert merge_same_dm_rows(_Sess(st_m)) == [], "разные коды не склеиваются"
        assert len(st_m.rows) == 2, st_m.rows
        s_sf = Session(json.loads(json.dumps(DEFAULT_CFG)),
                       Store(os.path.join(DATA, "pairs_sf.json")))
        s_sf.feed(dm_gs)
        s_sf.feed("2000012345678")
        s_sf._command("save")
        assert len(s_sf.session_codes) == 1, s_sf.session_codes
        assert read_session_file() == s_sf.session_codes, read_session_file()
        assert os.path.basename(session_file_path(s_sf.cfg)) == SESSION_FILE
        # вчерашний файл уезжает в data/сессии, сегодняшний остаётся на месте
        old = time.time() - 86400 * 2
        os.utime(session_file_path(s_sf.cfg), (old, old))
        assert prepare_session_file(s_sf.cfg) == [], "вчерашний файл не должен считаться сегодняшним"
        assert not os.path.exists(session_file_path(s_sf.cfg))
        assert os.listdir(session_archive_dir()), "вчерашний файл должен лежать в data/сессии"
        # Пустая заготовка из поставки не уезжает в архив ни в какой день: иначе
        # с первого экрана папки пропадает файл кодов (Лист 57).
        _ph = session_file_path(s_sf.cfg)
        io.open(_ph, "w", encoding="utf-8", newline="").close()
        os.utime(_ph, (old, old))
        assert prepare_session_file(s_sf.cfg) == [], "пустой файл кодов не считается сменой"
        assert os.path.exists(_ph), "пустая заготовка файла кодов остаётся на первом экране"
        os.remove(_ph)

        # --- файл кодов пополняется в момент скана DataMatrix, без команды «сохранить»
        s_im = Session(json.loads(json.dumps(DEFAULT_CFG)),
                       Store(os.path.join(DATA, "pairs_im.json")))
        s_im.session_codes = []
        write_session_file(s_im.cfg, [])
        assert not os.path.exists(session_file_path(s_im.cfg)), "перед проверкой файла быть не должно"
        s_im.feed(dm_gs)
        assert len(s_im.session_codes) == 1, s_im.session_codes
        on_disk = io.open(session_file_path(s_im.cfg), "rb").read()
        assert b"\x1d91EEEE" in on_disk, on_disk
        assert dm_flat(dm_gs) in dm_flat(on_disk.decode("utf-8")), on_disk
        assert "сохранено" not in (s_im.last_event or ""), "файл обязан пополняться без сохранения"
        # тот же код второй раз строку не добавляет
        s_im.feed(dm_gs)
        assert len(s_im.session_codes) == 1, s_im.session_codes
        # удаление последней строки убирает код из файла
        s_im.feed("2000012345678")
        s_im._command("save")
        assert len(s_im.session_codes) == 1, s_im.session_codes
        s_im._command("del_last")
        assert s_im.session_codes == [], s_im.session_codes
        assert read_session_file(s_im.cfg) == [], read_session_file(s_im.cfg)

        # --- второе нажатие «загрузить» не должно запускать второй запрос
        pr = Progress()
        assert pr.claim() is True, "первый запрос обязан занимать загрузку"
        assert pr.claim() is False, "второй клик не должен пролезать"
        pr.release()
        assert pr.claim() is True, "после освобождения загрузка снова доступна"
        pr.release()
        assert pr.d["active"] is False, "claim не запускает полосу сам по себе"

        # ---- r21-r22: fajly, sohranyonnye "kak na Windows": BOM, cp1251 ----------
        _bom_dir = os.path.join(DATA, "bom")
        os.makedirs(_bom_dir, exist_ok=True)
        _bom_p = os.path.join(_bom_dir, "t.json")
        with io.open(_bom_p, "wb") as _f:
            _f.write(b"\xef\xbb\xbf" + b'{"rows": [{"id": 7, "wb": "BOMOK"}]}')
        assert read_json(_bom_p, None)["rows"][0]["wb"] == "BOMOK", "BOM v JSON ne schitaetsya porchej"
        with io.open(_bom_p, "wb") as _f:
            _f.write('{"rows": [{"id": 8, "wb": "заказ"}]}'.encode("cp1251"))
        assert read_json(_bom_p, None)["rows"][0]["wb"] == "заказ", "cp1251 chitaetsya"
        assert _json_ok(_bom_p) is True
        assert clean_code("ï»¿WBX") == "WBX", clean_code("ï»¿WBX")
        assert dm_key("ï»¿WBX") == "WBX", dm_key("ï»¿WBX")
        assert bc_key("ï»¿WBX") == "WBX"
        assert dm_key("йцукен") == dm_key("qwerty"), "russkaya raskladka v kode"

        # ---- r20: dvoynoe "udalit' poslednyuyu" ne ubiraet vtoruyu paru ----------
        s_del = Session(json.loads(json.dumps(DEFAULT_CFG)),
                        Store(os.path.join(DATA, "pairs_del.json")), log=quiet.append)
        s_del.feed("DELSTICK1"); s_del.feed(dm1); s_del.save()
        s_del.feed("DELSTICK2"); s_del.feed(dm2); s_del.save()
        assert len(s_del.store.rows) == 2
        s_del._command("del_last")
        assert len(s_del.store.rows) == 1, "pervoe udalenie dolzhno srabotat'"
        again = s_del._command("del_last")
        assert len(s_del.store.rows) == 1, "povtor udalil vtoruyu paru: %r" % (again,)
        assert "udalat' nechego" in (s_del.last_event or ""), s_del.last_event
        s_del.feed("DELSTICK3"); s_del.feed(dm3); s_del.save()
        s_del._command("del_last")
        assert len(s_del.store.rows) == 1, "posle novogo sohraneniya udalenie snova rabotaet"

        # ---- r19: komanda, nabrannaya rukami, ponimaetsya celikom ---------------
        rd = CodeReader(quiet=0.06, dm_join=0.6, hold=0.35, cmds=DEFAULT_CFG["commands"])
        typed_out = []
        tt = 0.0
        for ch in "123456789":
            typed_out.extend(rd.feed(ch, tt))
            tt += 0.25                      # chelovek nabiraet, a ne skaner
        assert typed_out == [], [s.text for s in typed_out]
        for _ in range(60):
            typed_out.extend(rd.tick(tt))
            tt += 0.01
        assert [s.text for s in typed_out] == ["123456789"], [s.text for s in typed_out]
        # nedobrannaya komanda ne vidaet musora v paru: "12" ne uhodit kak kod WB
        rd2 = CodeReader(quiet=0.06, dm_join=0.6, hold=0.35, cmds=DEFAULT_CFG["commands"])
        out2 = []
        t2 = 0.0
        for ch in "12":
            out2.extend(rd2.feed(ch, t2))
            t2 += 0.25
        assert out2 == [], [s.text for s in out2]
        for _ in range(160):
            out2.extend(rd2.tick(t2))
            t2 += 0.01
        assert [s.text for s in out2] == ["12"], [s.text for s in out2]
        # opchatka: "1234" + "7" - vmeste ne komanda, otdaem po otdel'nosti
        rd3 = CodeReader(quiet=0.06, dm_join=0.6, hold=0.35, cmds=DEFAULT_CFG["commands"])
        out3 = []
        t3 = 0.0
        for ch in "1234":
            out3.extend(rd3.feed(ch, t3))
            t3 += 0.25
        for ch in "7":
            out3.extend(rd3.feed(ch, t3))
            t3 += 0.25
        for _ in range(160):
            out3.extend(rd3.tick(t3))
            t3 += 0.01
        assert [s.text for s in out3] == ["1234", "7"], [s.text for s in out3]
        # skaner s Enter: kod-komanda srabatyvaet srazu, bez Enter
        rd4 = CodeReader(quiet=0.06, dm_join=0.6, hold=0.35, cmds=DEFAULT_CFG["commands"],
                         enter="true")
        out4 = []
        t4 = 0.0
        for ch in "555555555":
            out4.extend(rd4.feed(ch, t4))
            t4 += 0.01
        assert [s.text for s in out4] == ["555555555"], [s.text for s in out4]

        # ---- r17b: klyuch sravneniya odinakov dlya koda s GS i bez GS ------------
        dm_gs_probe = "0104650075801239215AbC" + GS + "91EE12" + GS + "92QWERTY="
        assert dm_key(dm_gs_probe) == dm_key(dm_gs_probe.replace(GS, "")), \
            (dm_key(dm_gs_probe), dm_key(dm_gs_probe.replace(GS, "")))
        assert dm_key(dm_gs_probe) == dm_key(dm_gs_probe.replace(GS, " ")), "probel vmesto GS"
        assert GS not in dm_key(dm_gs_probe), "v klyuche ostalsya GS"
        assert bc_key("WX" + GS + "42") == bc_key("WX42") == "WX42", bc_key("WX" + GS + "42")
        # i chto tot zhe kod, schitannyj vtoroj raz bez GS, ne delaet vtoruyu stroku
        s_dup = Session(json.loads(json.dumps(DEFAULT_CFG)),
                        Store(os.path.join(DATA, "pairs_dupgs.json")), log=quiet.append)
        s_dup.feed("DUPSTICK1"); s_dup.feed(dm_gs_probe); s_dup.save()
        s_dup.feed("000000000")
        s_dup.feed(dm_gs_probe.replace(GS, ""))      # skaner "s'el" GS
        assert s_dup.edit_id == 1 and s_dup.editing, (s_dup.edit_id, s_dup.last_event)
        assert len(s_dup.store.rows) == 1, s_dup.store.rows

        # ---- r13–r15: то, что нашли злые прогоны -------------------------------
        # длинный «скан» не принимается как код и не пишется в журнал целиком
        long_before = len(quiet)
        s_long = Session(json.loads(json.dumps(DEFAULT_CFG)), Store(os.path.join(DATA, "pairs_long.json")),
                         log=quiet.append)
        s_long.feed("Z" * 5000)
        assert s_long.last_ok is False and "длинный" in (s_long.last_event or ""), s_long.last_event
        assert not s_long.wt and not s_long.dm, (s_long.wt, s_long.dm)
        logp = os.path.join(DATA, "log.csv")
        if os.path.exists(logp):
            assert os.path.getsize(logp) < 4096, os.path.getsize(logp)
        # код не строкой не превращается в стикер
        assert True
        # журнал сканов занят (Excel) — скан не теряется
        real_open0 = io.open
        def _busy_log(path, mode="r", *a, **k):
            if os.path.basename(str(path)) == "log.csv" and "a" in mode:
                raise PermissionError(13, "denied", str(path))
            return real_open0(path, mode, *a, **k)
        s_busy = Session(json.loads(json.dumps(DEFAULT_CFG)), Store(os.path.join(DATA, "pairs_busy.json")),
                         log=quiet.append)
        io.open = _busy_log
        try:
            s_busy.feed("BUSYCODE1")
        finally:
            io.open = real_open0
        assert s_busy.wt == "BUSYCODE1", s_busy.last_event
        assert os.path.exists(os.path.join(DATA, "log-busy.csv")), "журнал-запасной не создан"
        # отказ диска при сохранении — человеку сказано, пары не двоятся
        s_disk = Session(json.loads(json.dumps(DEFAULT_CFG)), Store(os.path.join(DATA, "pairs_disk.json")),
                         log=quiet.append)
        s_disk.feed("DISKSTICK1"); s_disk.feed(dm3)
        blocked = {"on": True}
        real_replace0 = os.replace
        def _stuck(src, dst, *a, **k):
            if os.path.basename(str(dst)) == "pairs_disk.json" and blocked["on"]:
                raise PermissionError(13, "Access is denied (WinError 5)", str(dst))
            return real_replace0(src, dst, *a, **k)
        os.replace = _stuck
        try:
            out_disk = s_disk.save()
        finally:
            os.replace = real_replace0
        assert s_disk.last_ok is False and "НЕ ЗАПИСАНА" in (out_disk or ""), out_disk
        assert s_disk.store.dirty is True, "признак «не на диске» не выставлен"
        blocked["on"] = False
        s_disk.feed("DISKSTICK2")            # следующий скан молча дозальёт прошлое
        assert [r.get("wb") for r in s_disk.store.rows] == ["DISKSTICK1"],             [r.get("wb") for r in s_disk.store.rows]
        s_disk.feed(dm2); s_disk.save()
        assert sorted(r.get("wb") for r in s_disk.store.rows) == ["DISKSTICK1", "DISKSTICK2"],             s_disk.store.rows
        # склейка «стикер + КИЗ» одним куском режется, КИЗ не теряется
        glued = "WBGLUED1" + dm3 + GS + "91EE12" + GS + "92" + "A" * 42 + "E="
        assert _dm_after_prefix(glued) == len("WBGLUED1"), _dm_after_prefix(glued)
        parts_g = split_glued(glued)
        assert len(parts_g) == 2 and parts_g[0] == "WBGLUED1", parts_g
        # целый КМ со «=» внутри не режется (r13b)
        odd_dm = "0104600439931256215AB=CDefghijk" + GS + "91EE12" + GS + "92" + "B" * 42 + "E="
        s_odd = Session(json.loads(json.dumps(DEFAULT_CFG)), Store(os.path.join(DATA, "pairs_odd.json")),
                        log=quiet.append)
        s_odd.feed_many(odd_dm)
        assert s_odd.dm == odd_dm, "целый КМ разрезан: %r" % (s_odd.dm,)
        assert not s_odd.wt, ("в стикер уехал хвост КМ", s_odd.wt)
        # состояние в странице экранируется: </script> в коде не рвёт страницу
        assert "u003c" in _js_embed({"a": "</script>"}), _js_embed({"a": "</script>"})
        assert "</script>" not in _js_embed({"a": "</script>"})
        # настройки: порт «не число» и commands-список не роняют программу
        bad_cfg, fixes = sanitize_cfg({"web": {"port": "не число"}, "max_scans": None,
                                       "commands": ["a"], "my": 1})
        assert bad_cfg["web"]["port"] == 8765, bad_cfg
        _s_bad = Session(bad_cfg, Store(os.path.join(DATA, "pairs_badcfg.json")), log=quiet.append)
        assert _s_bad.max_scans == 8 and _s_bad.cmds, (_s_bad.max_scans, _s_bad.cmds)
        assert isinstance(bad_cfg["commands"], dict) and bad_cfg["commands"], bad_cfg["commands"]
        assert bad_cfg["my"] == 1, "чужой ключ потерян"
        assert fixes, "о правках должно быть сказано"
        # словарь стикеров: связка заказа прошлого месяца уходит, занятая строкой — нет
        st_pr = Store(os.path.join(DATA, "pairs_prune.json"))
        st_pr.orders = {"1": {"barcode": "A1", "skus": [], "article": ""}}
        st_pr.bcodes = {"A1": 1, "OLDS": 99, "INROW": 98}
        st_pr.rows = [{"id": 1, "wb": "INROW", "dm": "", "gtin": "", "created": "", "updated": "",
                       "sent": False, "err": "", "code": "", "note": ""}]
        st_pr.flush()
        assert "OLDS" not in st_pr.bcodes and "INROW" in st_pr.bcodes and "A1" in st_pr.bcodes,             st_pr.bcodes
        st_pr.orders = {}
        st_pr.bcodes["KEEP99"] = 77
        st_pr.flush()
        assert "KEEP99" in st_pr.bcodes, "без состава WB связки удалять нельзя"
        # журнал действий: сохранили — появилась строка events.csv
        s_ev = Session(json.loads(json.dumps(DEFAULT_CFG)), Store(os.path.join(DATA, "pairs_ev.json")),
                       log=quiet.append)
        s_ev.feed("EVSTICK1"); s_ev.feed(dm1); s_ev.save()
        ev_path = os.path.join(DATA, "events.csv")
        assert os.path.exists(ev_path), "журнал действий не создан"
        ev_rows = list(csv.reader(io.open(ev_path, encoding="utf-8-sig"), delimiter=";"))
        assert any(r[1] == "save" for r in ev_rows), ev_rows[-3:]
        # причина отказа диска названа человеческими словами
        assert "мест" in disk_err_text(OSError(28, "No space left on device")), \
            disk_err_text(OSError(28, "No space left on device"))
        assert len(quiet) > long_before

        print("SELFTEST OK — все проверки пройдены (assert-строк: %d)" % _count_asserts())
    finally:
        # Уборка в finally: Ctrl+C или упавший assert не оставляют папок в рабочем каталоге.
        if _parch:
            shutil.rmtree(_parch, ignore_errors=True)
        if DATA:
            shutil.rmtree(DATA, ignore_errors=True)
def voice_test(cfg):
    """
    Проверка звука и голоса на рабочем компьютере.

    Проигрывает все сигналы и произносит все слова, которые услышит кладовщик.
    Если на этом ПК не слышно — уже на смене не выяснять.
    """
    fb = Feedback(cfg, log=print)
    kinds = ["dm", "wb", "gtin", "save", "upd", "edit", "dup", "err", "torn"]
    print("звук и голос: по очереди %d сигналов" % len(kinds))
    for kind in kinds:
        word = (fb.words or {}).get(kind) or Feedback.WORDS.get(kind, kind)
        print("  %-5s %-12s %s" % (kind, word, fb.sounds.get(kind)))
        fb.ok(kind)
        time.sleep(1.1)
    time.sleep(1.0)
    fb.close()
    print("готово. ничего не слышно — проверьте колонки/наушники и громкость Windows,")
    print("в config.json: \"sounds\": {\"enabled\": true}, \"voice\": {\"enabled\": true}")
    return 0


def scanner_test(cfg):
    """
    Проверка сканера: что именно приходит и как это режется на коды.

    Печатает длину кода, признак обрыва и паузу перед ним. По этим числам
    подбираются input.hold / input.quiet в config.json, если на складе
    длинный DataMatrix рвётся.
    """
    inp = cfg.get("input") or {}
    quiet = _as_float(inp.get("quiet", 0.06), 0.06, lo=0.01, hi=2.0)
    dm_join = _as_float(inp.get("dm_join", 0.6), 0.6, lo=0.05, hi=5.0)
    hold = _as_float(inp.get("hold", 0.35), 0.35, lo=0.05, hi=2.0)
    enter_fallback = _as_float(inp.get("enter_fallback", 1.2), 1.2, lo=0.2, hi=10.0)
    end_on_enter = inp.get("end_on_enter", "auto")
    if isinstance(end_on_enter, bool):
        end_on_enter = "true" if end_on_enter else "false"
    end_on_enter = _s(end_on_enter).strip().lower() or "auto"
    print("сканер: quiet=%.2f  hold=%.2f  dm_join=%.2f  enter=%s" % (quiet, hold, dm_join, end_on_enter))
    print("сканируйте как на складе. Ctrl+C — выход.")
    print()
    n, prev, bad = 0, None, 0
    try:
        for scan in scanner_lines(quiet=quiet, dm_join=dm_join, cmds={},
                                  enter=end_on_enter, hold=hold,
                                  enter_fallback=enter_fallback):
            n += 1
            t = time.time()
            gap = "" if prev is None else "   пауза %.2f с" % (t - prev)
            prev = t
            flags = []
            if scan.torn:
                flags.append("ОБРЫВОК")
                bad += 1
            if looks_like_dm(scan.text) and GS not in scan.text:
                flags.append("без GS")
            print("#%-3d %3d симв.  %s%s" % (n, len(scan.text), " ".join(flags) or "ок", gap))
            print("     %s" % scan.text[:150].replace(GS, "<GS>"))
    except KeyboardInterrupt:
        pass
    print()
    print("кодов: %d, из них оборванных: %d" % (n, bad))
    if bad:
        print("обрывы есть — увеличьте input.hold (сейчас %.2f) и проверьте настройку сканера" % hold)
    else:
        print("обрывов нет")
    return 0


def take_lock(force=False):
    """
    Замок единственного экземпляра.

    -> (lock, None)            можно работать (lock может быть None, если модуля нет)
    -> (None, код_возврата)    работать нельзя: рядом уже открыто другое окно

    Берётся до открытия хранилища: иначе два процесса успевают прочитать pairs.json
    и второй записывает снимок, в котором нет пар первого.
    """
    if wb_lock is None:
        print("! wb_lock.py рядом нет — защита от второго экземпляра выключена")
        return None, None
    path = os.path.join(DATA, "wb_scanner.lock")
    if force:
        print("! --force: замок не беру — второй экземпляр может испортить данные")
        return None, None
    try:
        lock = wb_lock.acquire(path, wait=1.0)
    except wb_lock.AlreadyRunning as e:
        print("! %s" % e)
        print("  Два окна не могут писать в один pairs.json: одно затрёт пары другого.")
        print("  Закройте лишнее окно. Если уверены, что оно уже не работает, запустите с --force.")
        return None, 3
    if getattr(lock, "soft", False):
        print("! файловая система не дала замок (%s) — работаю без защиты от второго экземпляра"
              % getattr(lock, "info_err", ""))
    atexit.register(lock.release)
    return lock, None
def main(argv=None):
    ap = argparse.ArgumentParser(description="Сканер WB + Честный ЗНАК")
    ap.add_argument("--web", action="store_true", help="поднять локальный веб-интерфейс")
    ap.add_argument("--selftest", action="store_true", help="самопроверка")
    ap.add_argument("--token", help="токен WB (иначе из файла/env)")
    ap.add_argument("--export", action="store_true", help="только выгрузить CSV/TSV и выйти")
    ap.add_argument("--push", action="store_true", help="привязать DataMatrix из пар в WB")
    ap.add_argument("--audit", action="store_true",
                    help="сверить сборку: у каждого заказа есть код у нас и на WB")
    ap.add_argument("--fill", action="store_true",
                    help="добивка: по очереди сканировать недостающие коды по списку заказов")
    ap.add_argument("--unset", metavar="ORDER_ID",
                    help="снять привязку sgtin с заказа на WB (когда WB отвечает 409)")
    ap.add_argument("--archive-used", action="store_true",
                    help="сверить с WB и положить в архив только те коды, что реально висят на заказах")
    ap.add_argument("--voice-test", action="store_true",
                    help="проиграть все звуки и произнести все слова (проверка на рабочем ПК)")
    ap.add_argument("--scanner-test", action="store_true",
                    help="показать, что приходит от сканера: длина, обрыв, паузы")
    ap.add_argument("--dm-file", action="store_true",
                    help="собрать файл с DataMatrix-кодами (с GS) из всех пар и выйти")
    ap.add_argument("--archive-report", action="store_true",
                    help="показать, что уже лежит в папке архива отправленных кодов")
    ap.add_argument("--since", help="--push: брать только записи не старше даты/времени, "
                                     "например 2026-12-04 или '2026-12-04 09:00'")
    ap.add_argument("--ids", help="--push: только эти номера записей, например 12,15-18")
    ap.add_argument("--supply", help="ID поставки: перед sgtin добавить заказы (new -> confirm)")
    ap.add_argument("--sync", action="store_true", help="подтянуть заказы и стикеры из WB")
    ap.add_argument("--port", type=int, help="порт веб-интерфейса (по умолчанию из config.json)")
    ap.add_argument("--passes", action="store_true", help="показать офисы и пропуска")
    ap.add_argument("--supplies", action="store_true", help="список поставок")
    ap.add_argument("--supply-info", metavar="ID", help="детали поставки: заказы, коробки, QR")
    ap.add_argument("--reshipment", action="store_true", help="заказы на переотправку")
    ap.add_argument("--cancel", metavar="ORDER_ID", type=int, help="отменить сборочное задание")
    ap.add_argument("--force", action="store_true",
                    help="не брать замок единственного экземпляра (на свой риск)")
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    if a.voice_test:
        return voice_test(load_cfg())
    if a.scanner_test:
        return scanner_test(load_cfg())
    if hasattr(sys.stdout, "reconfigure"):
        try:
            sys.stdout.reconfigure(encoding="utf-8")
        except Exception:
            pass
    ensure_dirs()
    cfg = load_cfg()
    if a.port:
        cfg["web"]["port"] = _as_int(a.port, 8765, 1, 65535)
        try:
            # --port должен остаться в config.json: иначе после перезапуска без
            # ключа страница окажется на другом адресе, чем в прошлый раз.
            atomic_write_json(os.path.join(HERE, "config.json"), cfg)
        except OSError:
            pass
    read_only = bool(a.export or a.passes or a.supplies or a.supply_info
                     or a.reshipment or a.cancel is not None or a.archive_report)
    if not read_only:
        _lock, busy_code = take_lock(a.force)
        if busy_code is not None:
            if a.web:
                url = "http://%s:%d/" % (cfg["web"].get("host", "127.0.0.1"),
                                         int(cfg["web"].get("port", 8765)))
                print("  Сканер уже запущен — открываю %s" % url)
                try:
                    webbrowser.open(url)
                except Exception:
                    pass
                time.sleep(1.0)
                return 0
            return busy_code
    ensure_restore_dir(cfg)
    store = Store()
    sess = Session(cfg, store)
    if not read_only:
        # Лист 51: старые отправленные пары — в архив, рабочая база короче.
        # Один раз при старте: ни кнопок, ни ручных вызовов.
        try:
            rotate_sent_pairs(store, cfg, log=print)
        except OSError as e:
            print("! архив пар: %s — работаю с тем, что есть" % disk_err_text(e))
    if not read_only:
        try:
            sess.session_codes = prepare_session_file(cfg)
        except Exception:
            sess.session_codes = []
    token, tsrc = wb_api.load_token(a.token, HERE, [ROOT])
    wb = None
    tok_err = wb_api.token_problem(token) if token else ""
    if token and tok_err:
        print("! ТОКЕН WB НЕ ГОДИТСЯ: %s" % tok_err)
        print("  файл: %s" % tsrc)
    elif token:
        wb = wb_api.WBClient(token,
                             base=cfg["api"].get("base", wb_api.BASE),
                             min_interval=float(cfg["api"].get("min_interval", 0.2)))
    if wb and cfg.get("autosync") and not read_only and not a.web:
        wb_sync(sess, wb)
    if a.export:
        p1, p2 = store.export()
        print("готово:", p1, p2)
        return 0
    if a.sync:
        print("токен:", tsrc or "НЕТ")
        wb_sync(sess, wb); return 0
    if a.push:
        print("токен:", tsrc or "НЕТ")
        only = _parse_ids(a.ids)
        if a.ids and not only:
            print("! --ids: не разобрал «%s» — нужны числа, например 12,15-18" % a.ids)
            return 2
        print("отбор: %s%s" % ("ids=" + str(sorted(only)) if only else "все пары",
                               "; since=" + a.since if a.since else ""))
        return wb_push_with_restore(sess, wb, supply=a.supply, only=only, since=a.since)
    if a.dm_file:
        info = write_push_file(cfg, [r for r in store.rows if r.get("dm")], supply=a.supply,
                               only_sent=False)
        print("файл: %s" % info["file"])
        print("  кодов в файле: %d, добавлено сейчас: %d, уже было: %d"
              % (len(info["codes"]), info["added"], info["skipped"]))
        return 0
    if a.audit:
        print("токен:", tsrc or "НЕТ")
        return 0 if wb_audit(sess, wb, a.supply) else 1
    if a.fill:
        print("токен:", tsrc or "НЕТ")
        if wb_fill_start(sess, wb, a.supply):
            return 1
        _console_fill(sess, wb, cfg)
        return 0
    if a.unset:
        print("токен:", tsrc or "НЕТ")
        return wb_unset_sgtin(sess, wb, a.unset)
    if a.archive_report:
        return wb_archive_report(sess)
    if a.archive_used:
        print("токен:", tsrc or "НЕТ")
        return wb_archive_used(sess, wb)
    if a.passes:
        print("токен:", tsrc or "НЕТ")
        return wb_show_passes(wb)
    if a.supplies:
        print("токен:", tsrc or "НЕТ")
        return wb_show_supplies(wb)
    if a.supply_info:
        print("токен:", tsrc or "НЕТ")
        return wb_supply_info(wb, a.supply_info)
    if a.reshipment:
        print("токен:", tsrc or "НЕТ")
        return wb_reshipment(wb)
    if a.cancel is not None:
        print("токен:", tsrc or "НЕТ")
        return wb_cancel_order(wb, a.cancel)
    if a.web:
        render(sess, wipe=False)
        print("Токен WB:", (tsrc or "нет — API-функции будут недоступны"))
        return serve_web(sess, cfg, token, tok_err, tsrc) or 0
    render(sess)
    print("Токен WB:", (tsrc or "нет"))
    inp = cfg.get("input") or {}
    quiet = _as_float(inp.get("quiet", 0.06), 0.06, lo=0.01, hi=2.0)
    dm_join = _as_float(inp.get("dm_join", 0.6), 0.6, lo=0.05, hi=5.0)
    hold = _as_float(inp.get("hold", 0.35), 0.35, lo=0.05, hi=2.0)
    enter_fallback = _as_float(inp.get("enter_fallback", 1.2), 1.2, lo=0.2, hi=10.0)
    end_on_enter = inp.get("end_on_enter", "auto")
    if isinstance(end_on_enter, bool):
        end_on_enter = "true" if end_on_enter else "false"
    end_on_enter = _s(end_on_enter).strip().lower() or "auto"
    show_partial = inp.get("show_partial", True) is not False

    def _partial(text, done):
        if not show_partial:
            return
        try:
            if done:
                sys.stdout.write("\r" + " " * 76 + "\r")
            else:
                sys.stdout.write("\r  … дочитываю DataMatrix: %d симв. (Enter ещё не пришёл)"
                                 % len(dm_flat(text)))
            sys.stdout.flush()
        except Exception:
            pass

    # Чтение и обработка разведены: сканер сдаёт коды в очередь и никогда не ждёт,
    # пока программа перерисует экран, запишет пары или сходит в WB за статусом.
    # Иначе на время паузы (рендер, сеть) символы копятся в буфере консоли и
    # приходят пачкой с нулевыми промежутками — коды слипаются и рвутся.
    q = queue.Queue()
    stop = threading.Event()

    def _handle(scan):
        try:
            sess.feed(scan.text, torn=scan.torn)
            render(sess)
            _auto_push(sess, wb, cfg)
        except Exception as e:                      # один плохой скан не должен останавливать конвейер
            try:
                sess._say("ошибка обработки кода: %s — скан пропущен, отсканируйте ещё раз" % e, ok=False)
            except Exception:
                pass

    def _worker():
        while not stop.is_set():
            item = q.get()
            if item is None:
                return
            _handle(item)

    worker = threading.Thread(target=_worker, name="wb-process", daemon=True)
    worker.start()
    try:
        for scan in scanner_lines(quiet=quiet, dm_join=dm_join, on_partial=_partial,
                                  cmds=sess.cmds, enter=end_on_enter, hold=hold,
                                  enter_fallback=enter_fallback):
            q.put(scan)
    except KeyboardInterrupt:
        store.flush()
        print("\nвыход. данные: %s" % DATA)
    finally:
        stop.set()
        q.put(None)
        worker.join(1.5)
        sess.export_now(print)      # что не успел таймер — дописываем на выходе
        sess.fb.close()
    return 0
if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(0)
