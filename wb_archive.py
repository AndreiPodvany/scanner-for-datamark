"""
wb_archive.py — архив DataMatrix-кодов, реально отправленных в Wildberries.

Что делает
----------
1. Кладёт отправленные коды в папку рядом с программой:

       отправить в дата матрикс списанные коды/
           2026-12-04/
               2026-12-04_07-45-12_04650075801234.txt
               2026-12-04_07-46-03_04600439931256.txt

   Подпапка — по дате отправки. Файл — по товару (GTIN).
   В одном txt всегда ОДИН товар; единиц этого товара — сколько угодно.

2. В шапке файла: дата и время отправки, GTIN, число кодов, номера заказов WB.

3. Ведёт реестр отправленного (data/отправленные_коды.json), чтобы один и тот же
   код не уехал в WB и не лёг в архив дважды. Код, попавший в реестр, повторно
   не пишется: ни в новый файл, ни в существующий.

4. Правило «перезаписанные не берём» соблюдается на уровне вызывающего кода:
   сюда приходят только строки, по которым WB ответил успехом (sent=True).
   Здесь это проверяется ещё раз — строка с err или без dm отбрасывается.

Только стандартная библиотека.
"""
import io
import os
import re
import threading
import time
HERE = os.path.dirname(os.path.abspath(__file__))
DATA = os.path.join(HERE, "data")
ARCHIVE_DIRNAME = "отправить в дата матрикс списанные коды"
REGISTRY_NAME = "отправленные_коды.json"
_lock = threading.RLock()
def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")
GS = "\x1d"

def norm(code):
    """Плоская форма: реестр, дедупликация, сверка с ответом WB."""
    return re.sub(r"[\s]+", "", str(code or ""))

def norm_gs(code):
    """
    Форма для файла ДатаМатрикс: GS (0x1D) остаётся на месте.

    Стираются только пробелы/табы/переводы строк. Сам разделитель полей
    трогать нельзя — без него код в файле не прочитается.
    """
    return re.sub(r"[ \t\r\n\f\v]+", "", str(code or "")).strip(GS)
def gtin_digits(s):
    return re.sub(r"\D", "", str(s or ""))
def gtin_key(s):
    """
    Канонический GTIN: только цифры, дополненные нулями до 14.
    GTIN-13 «4650075801234» и GTIN-14 «04650075801234» — один товар,
    иначе коды одной коробки разъехались бы по двум файлам.
    """
    d = gtin_digits(s)
    return d.zfill(14) if 0 < len(d) <= 14 else d
def safe_name(s):
    return re.sub(r"[^\w.\-]+", "-", str(s or "")).strip("-") or "нет"
def archive_dir(cfg=None):
    """
    Папка-архив. По умолчанию — рядом с программой (не внутри data/),
    чтобы её было видно в проводнике. push.dir в config.json:
      * относительный путь — от папки программы;
      * абсолютный — как есть.
    """
    name = ((cfg or {}).get("push") or {}).get("dir") or ARCHIVE_DIRNAME
    return name if os.path.isabs(name) else os.path.join(HERE, name)
def registry_path(cfg=None):
    p = ((cfg or {}).get("push") or {}).get("registry")
    if p:
        return p if os.path.isabs(p) else os.path.join(HERE, p)
    return os.path.join(DATA, REGISTRY_NAME)
def _dm_gtin_from_code(code):
    ""
    c = norm(code)
    m = re.search(r"(?:^|\x1d)01(\d{14})", c)
    if m:
        return m.group(1)
    m = re.search(r"01(\d{14})21", c)
    return m.group(1) if m else ""
def load_registry(cfg=None):
    """
    -> {'codes': {<код>: {'order':..., 'gtin':..., 'time':..., 'file':...}},
        'version': 1}

    Битый файл не должен ломать отправку: читаем как пустой, но рядом
    остаётся .bak (пишет atomic_write), а сам битый файл переименовывается.
    """
    import json
    p = registry_path(cfg)
    if not os.path.exists(p):
        return {"version": 1, "codes": {}}
    try:
        with io.open(p, "r", encoding="utf-8") as f:
            raw = json.load(f)
        if not isinstance(raw, dict):
            raise ValueError("не объект")
        raw.setdefault("codes", {})
        if not isinstance(raw["codes"], dict):
            raw["codes"] = {}
        raw["version"] = raw.get("version") or 1
        return raw
    except Exception:
        try:
            broken = "%s.broken-%s" % (p, time.strftime("%Y%m%d-%H%M%S"))
            os.replace(p, broken)
        except OSError:
            pass
        return {"version": 1, "codes": {}}
def save_registry(reg, cfg=None):
    import json
    p = registry_path(cfg)
    os.makedirs(os.path.dirname(p) or ".", exist_ok=True)
    tmp = p + ".tmp"
    with io.open(tmp, "w", encoding="utf-8") as f:
        json.dump(reg, f, ensure_ascii=False, indent=1)
    os.replace(tmp, p)
    return p
def already_sent(code, cfg=None):
    ""
    c = norm(code)
    if not c:
        return None
    return load_registry(cfg)["codes"].get(c)
def write_sent(cfg, rows, stamp=None, dry=False):
    """
    Записать в архив коды, по которым WB подтвердил привязку.

    rows — строки пар: {id, dm, gtin, wb_api|wb, sent, err}

    Раскладка (одна папка на дату, один файл на товар в этой папке):

        отправить в дата матрикс списанные коды/
            2026-12-04/
                2026-12-04_04650075801234.txt     <- только этот товар
                2026-12-04_04600439931256.txt     <- только этот товар

    Файл товара за день ОДИН: повторная отправка в тот же день дописывается
    в конец с новой строкой «# --- дописано <дата время>, кодов N».

    Возвращает {'files': [...], 'codes': [...], 'skipped': [...], 'dir': ...}.
    skipped — коды, уже лежащие в реестре: второй раз в архив не пишутся.
    dry=True — ничего не создавать, только посчитать.
    """
    stamp = stamp or now()
    day = stamp[:10]
    root = archive_dir(cfg)
    folder = os.path.join(root, day)
    groups, order = {}, []
    for r in rows or []:
        dm = norm(r.get("dm"))
        if not dm:
            continue
        if r.get("err"):
            continue
        if r.get("sent") is False:
            continue
        gtin = gtin_key(r.get("gtin")) or gtin_key(_dm_gtin_from_code(dm))
        key = gtin or ("id:%s" % r.get("id"))
        if key not in groups:
            groups[key] = {"gtin": gtin, "items": []}
            order.append(key)
        groups[key]["items"].append(r)
    reg = load_registry(cfg)
    done = reg["codes"]
    # skip_used: учитывать общий реестр отправленного. По умолчанию — НЕТ.
    #
    # Раньше код, однажды попавший в реестр (data/отправленные_коды.json), больше
    # никогда не записывался ни в один файл архива: повторный проход по тем же парам
    # целиком уходил в «уже были в архиве». После восстановления кодов это мешало —
    # файл дня оставался без восстановленных строк. Теперь реестр это справка,
    # а от дублей защищает сам файл: один код дважды в один txt не попадёт.
    skip_used = bool(((cfg or {}).get("push") or {}).get("skip_used", False))
    made, written, skipped, dup = [], [], [], []
    for key in order:
        grp = groups[key]
        uniq, seen = [], set()
        for r in grp["items"]:
            dm = norm(r["dm"])
            if dm in seen:
                dup.append(dm)
                continue
            seen.add(dm)
            uniq.append((dm, r))
        if not uniq:
            continue
        tag = grp["gtin"] or ("без-gtin_id%s" % safe_name(uniq[0][1].get("id")))
        path = os.path.join(folder, "%s_%s.txt" % (day, safe_name(tag)))
        append = os.path.exists(path)
        in_file = set()
        if append:
            try:
                with io.open(path, "r", encoding="utf-8", errors="replace") as f:
                    for ln in f:
                        t = ln.strip()
                        if t and not t.startswith("#"):
                            in_file.add(norm(t) or t)
            except OSError:
                in_file = set()
        codes = []
        for dm, r in uniq:
            if dm in in_file or (skip_used and dm in done):
                skipped.append(dm)
                continue
            codes.append((dm, r))
        if not codes:
            continue
        orders = []
        for _dm, r in codes:
            o = r.get("wb_api") or r.get("wb") or ""
            if o and str(o) not in orders:
                orders.append(str(o))
        if not dry:
            os.makedirs(folder, exist_ok=True)
            with io.open(path, "a" if append else "w", encoding="utf-8",
                         newline="\r\n") as f:
                if not append:
                    f.write("\n".join([
                        "# Отправка DataMatrix в Wildberries (sgtin)",
                        "# Дата и время отправки: %s" % stamp,
                        "# Товар (GTIN): %s" % (grp["gtin"] or "не определён"),
                        "# Кодов в первой отправке: %d" % len(codes),
                        "# Заказы WB: %s" % (", ".join(orders) or "—"),
                        "# " + "-" * 60,
                    ]) + "\n")
                else:
                    f.write("\n".join([
                        "# --- дописано %s, кодов %d, заказы: %s ---"
                        % (stamp, len(codes), ", ".join(orders) or "—"),
                    ]) + "\n")
                for dm, _r in codes:
                    f.write((norm_gs(_r.get("dm")) or dm) + "\n")
        for dm, r in codes:
            done[dm] = {"order": str(r.get("wb_api") or r.get("wb") or ""),
                        "gtin": grp["gtin"],
                        "time": stamp,
                        "file": os.path.join(day, os.path.basename(path))}
            written.append(dm)
        if path not in made:
            made.append(path)
    if not dry and written:
        save_registry(reg, cfg)
    return {"files": made, "codes": written, "skipped": skipped,
            "dup": dup, "dir": root, "day": day, "note": ""}
def stats(cfg=None):
    ""
    root = archive_dir(cfg)
    days, files = [], []
    if os.path.isdir(root):
        for d in sorted(os.listdir(root)):
            p = os.path.join(root, d)
            if os.path.isdir(p) and re.match(r"^\d{4}-\d{2}-\d{2}$", d):
                days.append(d)
                files.extend(os.path.join(d, f) for f in sorted(os.listdir(p))
                             if f.endswith(".txt"))
    return {"dir": root, "days": days, "files": files,
            "codes": len(load_registry(cfg)["codes"])}
