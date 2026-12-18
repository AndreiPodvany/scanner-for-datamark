# -*- coding: utf-8 -*-
"""
wb_km.py — разбор и проверка кодов маркировки (DataMatrix «Честного ЗНАКа»).

Здесь живёт весь предметный слой кодов, и только он: что такое код, из каких
полей он состоит, как выглядит испорченный сканером код и как понять, что два
разных текста — это одна и та же физическая единица товара.

Модуль ничего не знает про файлы, базу, WB и веб: на вход строка, на выход
значения. Поэтому его целиком проверяет --selftest и сценарные тесты, а
wb_scanner.py только спрашивает.

Что важно для тех, кто будет править:

  * dm_flat()   — код без пробелов и GS.
  * km_parts()  — единственный разбор кода на GTIN / серийник / 91 / 92.
  * km_split()  — то же, но кортежем (старый вид, чтобы не переписывать всех).
  * km_check()  — жёсткие и мягкие замечания по правилам R1–R6.
  * dm_item()   — ключ «это та же единица товара».
  * dm_ready_for_file() — можно ли печатать строку в «ДатаМатрикс».
"""
import re
import base64

GS = "\x1d"


def _s(v):
    """Аккуратно привести что угодно к строке: None -> ""."""
    return "" if v is None else str(v)

# ---------------------------------------------------------------- раскладка
# RU (ЙЦУКЕН) -> EN (US): символ, набранный в русской раскладке -> символ,
# который должен был быть. Строки выровнены по ФИЗИЧЕСКИМ клавишам, по 47
# клавиш на строку: одно и то же место в обеих строках = одна и та же клавиша.
# Взято из личного AHK-скрипта пользователя и сверено с клавиатурой
# (layout_map.py, Лист 44): расхождений нет.
_RU_LOWER = "ё1234567890-=йцукенгшщзхъ\\фывапролджэячсмитьбю."
_EN_LOWER = "`1234567890-=qwertyuiop[]\\asdfghjkl;'zxcvbnm,./"
_RU_UPPER = "Ё!\"№;%:?*()_+ЙЦУКЕНГШЩЗХЪ/ФЫВАПРОЛДЖЭЯЧСМИТЬБЮ,"
_EN_UPPER = "~!@#$%^&*()_+QWERTYUIOP{}|ASDFGHJKL:\"ZXCVBNM<>?"


# Пары, где символы совпадают (1 5 8 9 0 - = ! % * ( ) _ + и обратный слэш),
# в карту не попадают: переводить нечего. Пропуск пары «. -> /» ломал base64
# (Лист 43): под русской раскладкой клавиша «/» отдаёт точку.
CYR2LAT = {ru: en for ru, en in zip(_RU_LOWER + _RU_UPPER, _EN_LOWER + _EN_UPPER) if ru != en}
CYR_RE = re.compile(r"[а-яёА-ЯЁ]", re.I)


def has_cyr(s):
    return bool(CYR_RE.search(s or ""))
def cyr2lat(s):
    ""
    return "".join(CYR2LAT.get(ch, ch) for ch in (s or ""))
def latin_variant(s):
    s = s or ""
    return cyr2lat(s) if has_cyr(s) else s
INVISIBLE = frozenset("\ufeff\u200b\u200c\u200d\u2060\u00ad\u180e")


_PLAIN_CODE = re.compile(r"^[\x20-\x7e\x1d]*$")


def clean_code(raw):
    """Убирает переводы строк и служебные символы сканера.

    GS (0x1D) — разделитель полей DataMatrix — сохраняется как есть: это часть
    кода ЧЗ, без него ни ДатаМатрикс, ни WB не разберут, где кончился серийник
    и начался 91/92. FNC1 (0xE8) — тот же разделитель, приводится к GS.
    '*' по краям — разделитель Code39, сканер шлёт его вместе с кодом.
    ']Cn' в начале — AIM-идентификатор (некоторые сканеры его добавляют).

    Обычный код (печатные символы и GS) обрабатывается коротким путём: раньше
    каждый символ прогонялся через генератор с четырьмя ord(), и выгрузка
    20 000 строк тратила на это три секунды.
    """
    s = (raw if isinstance(raw, str) else str(raw or ""))
    if s.startswith("\u00ef\u00bb\u00bf") or s.startswith("\ufeff"):
        # BOM, pereehavshij v tekst: "\u00ef\u00bb\u00bf" - eto EF BB BF, prochitannye
        # kak latinica-1 (tak byvaet posle peresohraneniya fajla ili vstavki iz Excel).
        s = s.lstrip("\ufeff").replace("\u00ef\u00bb\u00bf", "")
    if s[:1] not in ("[", "]") and _PLAIN_CODE.match(s):
        return s.strip().strip("*").strip().strip('"')
    # FNC1 (0xE8) — тот же разделитель, что GS.
    s = s.replace("\xe8", GS)
    # Всё, что не может быть частью кода, выкидываем сразу: переводы строк, \t, \x00,
    # остальные управляющие символы (0x01..0x1F кроме GS, 0x7F..0x9F), «одиночные»
    # суррогаты (из них нельзя собрать utf-8 — на них падала запись журнала) и
    # невидимые метки (BOM, zero-width, мягкий перенос).
    s = "".join(ch for ch in s
                if ch == GS or (ord(ch) >= 0x20 and ord(ch) != 0x7F
                                and not 0x7F <= ord(ch) <= 0x9F
                                and not 0xD800 <= ord(ch) <= 0xDFFF
                                and ch not in INVISIBLE))
    s = s.replace("\u00a0", " ")          # неразрывный пробел присылают Excel/Word
    s = s.replace("\u00ef\u00bb\u00bf", "")   # BOM, прочитанный как три символа latinicy-1
    s = re.sub(r"^\[\)>[^\x1d]*\x1d?", "", s)
    s = re.sub(r"^\][A-Za-z]\d", "", s)
    s = s.strip().strip("*").strip().strip('"')
    return s


def logical_len(s):
    return len(re.sub(r"[\s\x1d]+", "", s or ""))


DM_MAX_LEN = 130          # рабочий предел длины КИЗ с криптохвостом (91/92)
CRYPTO_LEN = 44           # base64 в поле 92 у Честного ЗНАКа — ровно 44 символа
RE_DM_START = re.compile(r"01\d{14}21")


def dm_flat(code):
    """Код без разделителей: для сравнения, поиска и «короткой» формы для WB."""
    return re.sub(r"[\s\x1d]+", "", code or "")


RE_KM_HEAD = re.compile(r"^01\d{14}21")


def fix_km_punct(code):
    """
    Вернуть «/» на место точки в base64-полях КМ (91 и 92).

    Сканер отдаёт символы как клавиатура, и при русской раскладке клавиша «/»
    приходит точкой. В base64-алфавите (A-Z a-z 0-9 + / =) точки не бывает,
    поэтому в полях 91/92 точка — всегда испорченный «/». Раньше такой код
    объявлялся «битым» и не принимался вовсе — сканер просто переставал
    работать. Правильнее починить символ: контрольная сумма КМ от этого не
    страдает, «/» — законный символ base64.
    """
    s = code if isinstance(code, str) else str(code or "")
    if "." not in s:
        return s
    if not RE_KM_HEAD.match(dm_flat(s)):
        return s                      # не КМ: в штрихкоде точка законна, не трогаем
    i = s.rfind("92")
    if i >= 0:
        head, tail = s[:i + 2], s[i + 2:]
        if not re.search(r"[^A-Za-z0-9+/=.\x1d ]", tail):
            # правим только хвост после последнего «92»: левее — GTIN и серийник,
            # где точка может быть настоящей
            return head + tail.replace(".", "/")
    # обрывок без 92: поле 91 — 4 символа base64 сразу после «91»
    return re.sub(r"91([A-Za-z0-9+/=.]{4})(?=$|[\x1d ])",
                  lambda m: "91" + m.group(1).replace(".", "/"), s)


def _gs_split_tail(body):
    """
    Вставить GS в «хвост» после серийника.

    Границу серийника ищет тот же cut_crypto_tail, что и разбор кода, поэтому
    GS встаёт ровно туда, где ДатаМатрикс ждёт конец поля 21.
    """
    serial = cut_crypto_tail(body)
    if not serial or serial == body:
        return body
    tail = body[len(serial):]
    if not tail.startswith("91") or len(tail) <= 2:
        return serial + GS + tail
    key, rest = tail[2:6], tail[6:]
    if not rest:
        return serial + GS + "91" + key
    if re.match(r"9\d", rest):
        return serial + GS + "91" + key + GS + rest
    # Хвост не начинается с AI 9x (92/93) — где кончается поле 91, неизвестно.
    # Границу не выдумываем: код уйдёт как пришёл и попадёт под предупреждение «нет GS».
    return body


_DM_GS_CACHE = {}
_DM_GS_CACHE_MAX = 20000      # больше не держим: 20 тыс. кодов — это вся смена


def dm_with_gs(code):
    """
    Каноническая форма DataMatrix: поля разделены GS (0x1D).

    Сканер прислал GS — границы сохраняем ровно как пришли.
    Сканер «съел» GS (FNC1, пробел или вообще ничего) — восстанавливаем по
    структуре ЧЗ: 01<GTIN14>21<серийник> GS 91<код проверки> GS 92<криптохвост>.
    Без этого серийник поглощает 91 и криптохвост, и в ДатаМатрикс/на печать
    уходит склейка, которую никто не прочитает.

    Результат запоминается по исходной строке: выгрузка CSV/TSV идёт после каждого
    сохранения и пересчитывать один и тот же код заново незачем.
    """
    key = code if isinstance(code, str) else str(code or "")
    cached = _DM_GS_CACHE.get(key)
    if cached is not None:
        return cached
    out = _dm_with_gs_calc(key)
    if len(_DM_GS_CACHE) >= _DM_GS_CACHE_MAX:
        _DM_GS_CACHE.clear()
    _DM_GS_CACHE[key] = out
    return out


def _dm_with_gs_calc(key):

    """
    Каноническая форма DataMatrix: поля разделены GS (0x1D).

    Сканер прислал GS — границы сохраняем ровно как пришли.
    Сканер «съел» GS (FNC1, пробел или вообще ничего) — восстанавливаем по
    структуре ЧЗ: 01<GTIN14>21<серийник> GS 91<код проверки> GS 92<криптохвост>.
    Без этого серийник поглощает 91 и криптохвост, и в ДатаМатрикс/на печать
    уходит склейка, которую никто не прочитает.
    """
    s = clean_code(key)
    # Кириллица вместо латиницы (русская раскладка у сканера-клавиатуры) должна уйти
    # в латиницу ЗДЕСЬ, в каноне: иначе код уезжает в pairs.json и в CSV кириллицей,
    # km_check ругается «недопустимые символы», WB отвечает отказом, а принтер
    # печатает пустые квадраты. dm_parse и dm_key латиницу уже делали — канон нет.
    if has_cyr(s):
        s = cyr2lat(s)
    s = fix_km_punct(s)
    if not s:
        return s
    if GS in s:
        out = GS.join([p for p in re.split(r"[\s\x1d]+", s) if p])
        return re.sub(r"^(01\d{14})" + GS + r"(?=21)", r"\1", out)
    flat = dm_flat(s)
    if not RE_DM.match(flat):
        return s
    body = flat[16:]
    if body.startswith("21"):
        body = body[2:]
    return "01" + flat[2:16] + "21" + _gs_split_tail(body)


def dm_for_send(code):
    """Что уходит в WB: тот же код с GS, что и в ДатаМатрикс."""
    return dm_with_gs(code)
RE_DM_HEAD = re.compile(r"^01(\d{14})21(.{1,20}?)(?:$| (?=9[1-3])|\x1d)")
RE_DM = re.compile(r"^01\d{14}")
def dm_fields(code):
    """Разбить код маркировки на поля по GS (0x1D), FNC1 (0xE8) и пробелам.

    GS — единственный надёжный разделитель полей переменной длины, поэтому
    его нельзя «съедать» до разбора: иначе граница 21/91 теряется и серийник
    приходится угадывать по шаблону 9x. Здесь GS сохраняется как граница.
    """
    s = (code or "").replace("\xe8", "").replace("\x00", "")
    s = re.sub(r"^\[\)>[^\x1d]*\x1d?", "", s)
    s = s.replace("\x1d", " ")
    return [f for f in re.split(r"[\s]+", s) if f]
def dm_gtin(code):
    """GTIN-14 из кода маркировки (или пустая строка)."""
    g, _sn = dm_parse(code)
    return g or ""


def dm_parse(code):
    """-> (gtin, serial) или (None, None).

    Порядок разбора:
      1. делим код по GS/пробелам и склеиваем обратно через GS — так границы
         полей переменной длины не теряются (это главная причина «обрезанного»
         серийника и «пропавшего» криптохвоста);
      2. 01<14 цифр> -> GTIN, дальше 21<серийник> до ближайшей границы;
      3. если GS сканер не прислал — режем серийник по началу AI 91/92/93.
    """
    fields = dm_fields(code)
    if not fields:
        return None, None
    joined = "\x1d".join(fields)
    if has_cyr(joined):
        joined = cyr2lat(joined)
    if not joined.startswith("01"):
        return None, None
    digits = joined[2:16]
    if len(digits) != 14 or not digits.isdigit():
        return None, None
    gtin, rest = digits, joined[16:].lstrip("\x1d")
    if rest.startswith("21"):
        rest = rest[2:]
    serial = rest.split("\x1d")[0]
    if not serial:
        parts = [x for x in rest.split("\x1d")[1:] if x]
        serial = parts[0] if parts else ""
    serial = cut_crypto_tail(serial)
    return gtin, serial[:20]
def cut_crypto_tail(serial):
    """Отрезать от серийника приклеенный криптохвост (91… 92…), если GS не пришёл.

    Серийники «Электронного знака»/ЧЗ бывают 6, 8, 13 и 20 символов, поэтому
    сначала ищем «91» ровно на такой длине, и только потом — по соседнему
    символу (перед AI 91 почти всегда стоит разделитель или не-буква).
    """
    m = re.search(r"91[A-Za-z0-9]{4}9[23][A-Za-z0-9+/]*={0,2}$", serial) or \
        re.search(r"91[A-Za-z0-9]{4}9[23][A-Za-z0-9+/]*={0,2}", serial)
    if m and m.start():
        return _serial_head(serial[:m.start()])
    for am in re.finditer(r"91", serial):
        if am.start() in (6, 8, 13, 20):
            return _serial_head(serial[:am.start()])
    for am in re.finditer(r"9[123]", serial):
        i = am.start()
        if i and not re.match(r"[A-Za-z0-9]", serial[i - 1]):
            return _serial_head(serial[:i])
    return _serial_head(serial)


def _serial_head(s):
    """Хвост серийника без разделителя-«%».

    Сканер иногда отдаёт разделитель полей как «%»: «ABC123%91EE12%92…». «%» перед
    следующим полем (91xxxx / 92…) — разделитель. «%» внутри AI 21 (50lr,qQSau%c5) —
    законный символ серийника и остаётся.
    """
    m = re.match(r"^(.*?)%(?=91[0-9A-Za-z]{4}(?:[^0-9A-Za-z]|$)|92[0-9A-Za-z+/=]{10,})", s)
    if m and m.group(1).strip(" %"):
        s = m.group(1)
    return s.strip(" %")
def _dm_tail(text):
    """Хвост КИЗ после серийника: что осталось от 91/92 и дальше.

    Нужна, чтобы отличить целый КИЗ (есть 92<криптохвост>) от
    оборванного (серийник есть, хвоста нет). Пустая строка —
    начала хвоста в коде нет вообще.
    """
    flat = dm_flat(text)
    if not flat.startswith("01") or len(flat) < 16:
        return ""
    body = flat[16:]
    if body.startswith("21"):
        body = body[2:]
    if GS in body:
        return body[body.index(GS):]
    cut = cut_crypto_tail(body)
    if cut and len(cut) < len(body):
        return body[len(cut):]
    return ""


def _dm_serial(text):
    """Серийник КИЗ ровно как он пришёл (для проверки длины)."""
    flat = dm_flat(text)
    if not flat.startswith("01") or len(flat) < 16:
        return ""
    body = flat[16:]
    if body.startswith("21"):
        body = body[2:]
    if GS in body:
        return body[:body.index(GS)]
    cut = cut_crypto_tail(body)
    return cut or body


def _dm_crypto(text):
    """Поле 92 (криптохвост) как оно пришло. Пустая строка — поля нет.

    Нужно, чтобы различать три разных случая:
      * 92 нет вообще          -> код оборван раньше криптохвоста;
      * 92 есть, но короче 40  -> криптохвост пришёл не весь (скан оборвался);
      * 92 и >= 40 символов    -> криптохвост целый, код закончен.
    Проверка «есть ли 92» считала оборванный хвост целым: код уходил в пару
    обрезком, а склейка не срабатывала.
    """
    flat = dm_flat(text)
    if not flat.startswith("01") or len(flat) < 16:
        return ""
    body = flat[16:]
    if body.startswith("21"):
        body = body[2:]
    if GS in body:
        after = body[body.index(GS):].lstrip(GS)
    else:
        serial = cut_crypto_tail(body)
        after = body[len(serial):] if serial and len(serial) < len(body) else ""
        after = after.lstrip(GS)
    if after.startswith("91"):
        rest = after[2:]
        rest = rest[4:] if len(rest) >= 4 else ""
        rest = rest.lstrip(GS)
        after = "92" + rest[2:] if rest.startswith("92") else ""
    if not after.startswith("92"):
        return ""
    return after[2:].strip()


CRYPTO_MIN = 40          # настоящий криптохвост ЧЗ короче не бывает


def _dm_has_crypt(text):
    """Криптохвост 92 на месте и полной длины — код закончен, склеивать нечего."""
    return len(_dm_crypto(text)) >= CRYPTO_MIN


def _dm_unfinished(text):
    """КИЗ недобран: криптохвоста (92) нет, а серийник не той длины.

    Серийники ЧЗ бывают 6, 8, 13 и 20 символов. Другая длина при полном
    отсутствии 92 означает, что код оборван посередине.
    """
    if not looks_like_dm(text):
        return False
    if _dm_has_crypt(text):
        return False
    return len(_dm_serial(text)) not in (6, 8, 13, 20)


def gtin_ok(digits):
    ""
    d = str(digits or "").strip()
    if not d.isdigit() or len(d) not in (8, 12, 13, 14):
        return False
    return gs1_check(d)


# ------------------------- проверка КМ (Лист 34) -------------------------
# Правила выведены из эталона 900 кодов ЧЗ: 01<GTIN14>21<серийник13>91<проверка4>92<хвост44>.
KM_TOTAL_LEN = 83
KM_TAIL_LEN = 44
# Алфавит серийника (поле 21) — 82 символа, встречались на 11700 символах эталона.
KM_SER_ALPH = frozenset("!\"%&'()*+,-./0123456789:;<=>?ABCDEFGHIJKLMNOPQRSTUVWXYZ_"
                        "abcdefghijklmnopqrstuvwxyz")
KM_B64 = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789+/")
# При одной «=» последний значащий символ base64 обязан быть из этого набора.
KM_CANON_LAST = frozenset("048AEIMQUYcgkosw")


def km_split(code):
    """-> (gtin, serial, vc, tail) или None.

    Сначала пробуем разбор по точным границам 83-символьного КМ (эталон), потом —
    по маркерам 91/92 с конца: серийники бывают 6, 8, 13 и 20 символов, и «91»
    может случайно встретиться внутри самого серийника.
    """
    flat = dm_flat(fix_km_punct(code))
    if flat.startswith("01") and len(flat) == KM_TOTAL_LEN \
            and flat[16:18] == "21" and flat[31:33] == "91" and flat[37:39] == "92":
        return flat[2:16], flat[18:31], flat[33:37], flat[39:39 + KM_TAIL_LEN]
    if not flat.startswith("01") or len(flat) < 18 or not flat[2:16].isdigit():
        return None
    rest = flat[16:]
    if rest.startswith("21"):
        rest = rest[2:]
    m = re.search(r"92([A-Za-z0-9+/]*={0,2})$", rest)
    tail = m.group(1) if m else ""
    head = rest[:m.start()] if m else rest
    m91 = re.search(r"91(.{4})$", head)
    if m91:
        return flat[2:16], head[:m91.start()], m91.group(1), tail
    return flat[2:16], head, "", tail


def km_check(code, head=None, vc=None):
    """Проверка КМ по правилам R1–R6. -> (hard, soft, fields)

    hard — код заведомо не пройдёт ЧЗ и WB: структура, контрольная цифра GTIN,
           не-base64 или неверная длина криптохвоста, неканоническая добивка.
    soft — подозрительно, но не доказано: другой первый символ серийника (другая
           партия), другой код проверки, хвост не той длины.

    head/vc — параметры партии: первый символ серийника и поле 91. Передаются из
    сессии, которая выучивает их по первому чистому коду.
    """
    hard, soft = [], []
    f = km_split(code)
    if not f:
        return (["не разбирается как КМ (ожидается 01<GTIN>21<серийник>91<проверка>92<хвост>)"],
                [], None)
    gtin, serial, code_vc, tail = f
    if not gtin_ok(gtin):
        hard.append("контрольная цифра GTIN %s не сходится" % gtin)
    if not serial:
        hard.append("серийник (поле 21) пустой")
    else:
        if len(serial) != 13:
            soft.append("серийник %d симв. вместо 13" % len(serial))
        bad = sorted(set(serial) - KM_SER_ALPH)
        if bad:
            hard.append("в серийнике недопустимые символы %r" % "".join(bad))
        if head and serial[0] != head:
            soft.append("серийник начинается с %r, а партия — с %r" % (serial[0], head))
    if not code_vc:
        # Отсутствие поля — не порча, а неполный код: такие бывают («Электронный
        # знак», ручной ввод). Жёстко бракуем только неверное содержимое.
        soft.append("нет поля 91 (код проверки)")
    else:
        bad = sorted(set(code_vc) - KM_B64)
        if bad:
            hard.append("в поле 91 не-base64 символы %r" % "".join(bad))
        if vc and code_vc != vc:
            soft.append("код проверки %r, а в партии %r" % (code_vc, vc))
    if not tail:
        soft.append("нет криптохвоста (поле 92) — код неполный")
    elif len(tail) != KM_TAIL_LEN:
        soft.append("криптохвост %d симв. вместо %d" % (len(tail), KM_TAIL_LEN))
    else:
        bad = sorted(set(tail) - KM_B64 - set("="))
        if bad:
            hard.append("в криптохвосте не-base64 символы %r" % "".join(bad))
        if tail[-1] != "=":
            hard.append("криптохвост не заканчивается «=» (там %r)" % tail[-1])
        elif tail[-2] not in KM_CANON_LAST:
            hard.append("побитая добивка base64: перед «=» стоит %r" % tail[-2])
        if not bad:
            try:
                if len(base64.b64decode(tail, validate=True)) != 32:
                    hard.append("криптохвост декодируется не в 32 байта")
            except Exception:
                hard.append("криптохвост не декодируется как base64")
    return hard, soft, f


def km_window(code):
    """Строка для сверки со вторым съёмом: те же поля, что проверяет km_check."""
    f = km_split(code)
    if not f:
        return []
    gtin, serial, code_vc, tail = f
    out = []
    for name, val, al in (("серийник", serial, KM_SER_ALPH),
                          ("проверка", code_vc, KM_B64),
                          ("криптохвост", tail, KM_B64 | set("="))):
        for i, ch in enumerate(val):
            if ch not in al:
                out.append("%s поз.%d: %r недопустим" % (name, i, ch))
    return out


def looks_like_dm(flat):
    return bool(RE_DM.match(re.sub(r"\s+", "", flat or "")))
def looks_partial_dm(code):
    """
    Похоже, что DataMatrix приехал не целиком: начало кода есть, конца нет.

    Зачем: сканер с длинным кодом иногда замолкает на 100-200 мс посреди кода
    (он ещё дочитывает символы). Жёсткое правило «тишина 90 мс = конец кода»
    режет такой код на два куска, и первый уходит в базу обрубком.

    Признаки обрыва:
      * набрано «0»/«01» и меньше 14 цифр GTIN — код только начался;
      * после «01<14 цифр>» нет «21» — не дошло до серийника;
      * после «21» меньше 6 символов серийника;
      * пришло 91, но не пришло 92 (в КИЗ Честного ЗНАКа оба поля обязательны
        для кодов с криптохвостом);
      * код короче 70 символов, а хвост уже начался (9x) — почти наверняка недобор.
    """
    flat = dm_flat(code)
    if not flat:
        return False
    if not flat.startswith("01"):
        return False                                 # ни один КИЗ не начинается иначе
    if len(flat) < 16:
        return True                                  # ещё набирается GTIN
    if len(flat) == 16 and gtin_ok(flat[2:16]):
        return False                                 # 01 + 14 цифр = целый GTIN, не обрывок
    if not flat.startswith("01") or len(flat) < 17:
        return False
    body = flat[16:]
    if body.startswith("21"):
        body = body[2:]
    if len(body) < 6:
        return True                                  # серийник не добрался
    has91 = "91" in body
    has92 = "92" in body
    if has91 and not has92:
        return True                                  # 91 есть, 92 ещё нет
    if len(flat) < 70 and (has91 or has92 or re.search(r"9[1-3]\d{0,4}$", body)):
        return True
    return False
def split_glued(text):
    """
    Два кода слиплись в один кусок (сканер отдал их без Enter между ними).

    Валидный DataMatrix не может содержать «01» + 14 цифр + «21» дважды,
    поэтому второе такое начало — это уже следующий код.
    """
    s = text or ""
    out, prev = [], 0
    for h in _glued_cuts(s):
        out.append(s[prev:h])
        prev = h
    out.append(s[prev:])
    # Первый кусок может быть «стикер WB + DataMatrix» без паузы между ними (веб-поле без Enter,
    # сканер, увидевший оба кода разом). Раньше такой кусок целиком принимался как «код WB»
    # длиной под сотню символов, а DataMatrix пропадал.
    cut = _dm_after_prefix(out[0])
    if cut:
        out[0:1] = [out[0][:cut], out[0][cut:]]
    if len(out) < 2:
        return [s]
    return [x for x in out if x.strip()]


def _dm_after_prefix(s):
    """
    Где в куске начинается целый КИЗ, прилипший к другому коду. 0 — резать нечего.

    Режем только наверняка: перед КИЗ стоит не меньше 4 печатных символов (стикер, номер
    заказа, команда — короче не бывают; одиночная буква — это Code ID сканера, её не трогаем),
    у GTIN сходится контрольная цифра и криптохвост (92) на месте. Случайное «01…21»
    внутри длинного цифрового стикера этих условий не выполнит.
    """
    s = s or ""
    if RE_DM_START.match(s.lstrip("\x1d \t")):
        return 0
    for m in re.finditer(r"(?=01(\d{14})21)", s):
        p = m.start()
        if p == 0 or len(clean_code(s[:p])) < 4:
            continue
        if not gtin_ok(m.group(1)):
            continue
        tail = s[p:]
        if _dm_has_crypt(tail) or _dm_has_crypt(latin_variant(tail)):
            return p
    return 0
def _split_tail_cmd(text, cmds):
    """
    Отрезать от куска команду, прилипшую к предыдущему коду.

    Рабочий случай: DataMatrix и «сохранить» пришли без паузы — в буфере
    лежит "<длинный КИЗ>123456789". Команду знаем точно (она в config.json),
    поэтому её можно отрезать, не угадывая границы DataMatrix.
    """
    s = _s(text)
    for c in sorted(cmds or (), key=len, reverse=True):
        if len(s) > len(c) and s.endswith(c) and s[:-len(c)].strip():
            return [s[:-len(c)], c]
    return [s]


def _split_after_padding(text):
    """
    Криптохвост КИЗ (поле 92) — это base64: «=» в нём стоит в самом конце.

    Значит «=» и следом ещё символы — это уже следующий код, прилипший к
    DataMatrix. Так режется слипшаяся пачка, даже если паузы между кодами не было.
    """
    s = _s(text)
    if not s.startswith("01"):
        return [s]
    m = re.search(r"=(?=[0-9A-Za-z])", s)
    if not m:
        return [s]
    cut = m.start() + 1
    return [s[:cut], s[cut:]]


def _split_after_crypto(text):
    """Отрезать прилипший код после криптохвоста КИЗ — только по концу поля 92.

    Раньше здесь стояла догадка «поле 92 всегда 44 символа». У реальных КИЗ ЧЗ
    оно бывает и 48, поэтому целый DataMatrix резался на 84 + 8 символов и в пару
    уходил обрывок. Длину больше не выдумываем: границу даёт сам криптохвост,
    а повторное начало DataMatrix ловит split_glued.
    """
    s = _s(text)
    if not s.startswith("01"):
        return [s]
    crypt = _dm_crypto(s)
    if len(crypt) < CRYPTO_MIN:
        return [s]
    pos = s.rfind(crypt)
    if pos < 0:
        return [s]
    end = pos + len(crypt)
    head, tail = s[:end], s[end:].lstrip("\x1d \t")
    if not tail.strip():
        return [s]
    return [head, tail]


def _dm_is_whole(s):
    """Кусок — это РОВНО ОДИН целый КриптоМаркировки код, а не два склеенных.

    Проверяем по делу: начало как у DataMatrix (01 + 14 цифр + 21), криптохвост
    полной длины есть и после него в куске ничего не осталось. Только такой
    кусок можно не резать вообще.
    """
    if not looks_like_dm(s) or not _dm_has_crypt(s):
        return False
    if _glued_cuts(s):
        return False          # внутри второе начало КИЗ — это два кода, а не один
    flat = re.sub(r"\s+", "", s or "")
    crypt = _dm_crypto(s)
    if not crypt:
        return False
    pos = flat.rfind(crypt)
    if pos < 0:
        return False
    return not flat[pos + len(crypt):].strip()


def _glued_cuts(s):
    """
    Где в куске начинается ВТОРОЙ целый КИЗ, приклеенный к первому без Enter.

    Режем только там, где до этого места первый код уже закончен (есть
    криптохвост 92 полной длины). Это защита от ложной склейки: серийник
    набора КМ может содержать «01» + цифры, но законченного 92 перед ним нет.
    """
    s = _s(s)
    cuts = []
    for m in RE_DM_START.finditer(s):
        if m.start() and _dm_has_crypt(s[:m.start()]):
            cuts.append(m.start())
    return cuts


def split_codes(text, cmds=None):
    """
    Разбить кусок от сканера на отдельные коды в порядке прихода.

    Режем только то, что можно резать без риска:
      * повторные начала DataMatrix («01» + 14 цифр + «21»);
      * известную команду в хвосте куска.
    Всё остальное (номер WB, штрихкод) остаётся отдельным куском — границы
    между кодами определяет CodeReader по паузам, а не по догадкам.
    """
    s = _s(text)
    if not s:
        return []
    # Целый КМ не режем НИКОГДА. Серийник набора КМ может содержать «=», «92»,
    # «01»+цифры — любая из этих примет рвала код пополам: первый кусок уходил
    # в базу обрубком, хвост — в «стикер WB» (проба r33 H6: терялся каждый
    # седьмой код при синхронизации в фоне). Сначала отрезаем команду в хвосте,
    # и только потом смотрим, резать ли остальное.
    tail = _split_tail_cmd(s, cmds)
    if len(tail) > 1 and _dm_is_whole(tail[0]):
        return [tail[0]] + [c for c in tail[1:] if c.strip()]
    if _dm_is_whole(s):
        return [s]
    out = []
    for part in split_glued(s):
        if not part.strip():
            continue
        for p in _split_after_padding(part):
            for r in _split_after_crypto(p):
                for q in _split_tail_cmd(r, cmds):
                    if q.strip():
                        out.append(q)
    return out


def gs1_check(digits):
    """Контрольная цифра GS1 (mod 10, веса 3/1 справа налево) для строки цифр.

    Один и тот же расчёт у GTIN и у SSCC — поэтому вынесен отдельно.
    """
    d = str(digits or "")
    if not d.isdigit() or len(d) < 2:
        return False
    body = [int(c) for c in d[:-1]]
    total = sum(v * (3 if i % 2 == 0 else 1) for i, v in enumerate(reversed(body)))
    return (10 - total % 10) % 10 == int(d[-1])
def sscc_ok(code):
    """18-значный SSCC с верной контрольной цифрой (20 знаков — с AI «00» впереди).

    Проверка цифры нужна, чтобы обычный 18-значный номер заказа WB не был
    принят за упаковку. SSCC всегда печатается с контрольным разрядом,
    а номер заказа — просто число, и «сойтись» случайно может лишь в 1 случае из 10.
    """
    d = re.sub(r"\D", "", code or "")
    if len(d) == 20 and d.startswith("00"):
        d = d[2:]
    if len(d) != 18:
        return False
    return gs1_check(d)
SUPPLY_RE = re.compile(r"^(?:WBMP|WB)[:\-]", re.I)
_PLAIN_KEY = re.compile(r"^[\x21-\x7e\x1d]*$")


def _dm_key_calc(code):
    ""
    """
    Ключ сравнения DataMatrix: без пробелов, латиница, верхний регистр.

    Обычный код (печатные символы без пробелов) идёт коротким путём. Раньше
    на каждую строку базы выполнялись регэксп, проверка на кириллицу и
    перекодировка — поиск по базе месяца (20 тыс. строк) тратил на это
    0.13 с на КАЖДЫЙ скан, хотя скан должен отвечать мгновенно.
    """
    s = code if isinstance(code, str) else str(code or "")
    if _PLAIN_KEY.match(s):
        # Bystryj put'. GS ubiraem tak zhe, kak medlennyj put' ubiraet \s+:
        # inache odin i tot zhe kod s GS i bez GS daval raznye klyuchi (sm. shablon
        # "9x" nizhe: skaner to dayot GS, to probel, to nichego).
        return s.replace(GS, "").upper()
    # Krakozyabry BOM, perevody strok i sluzhebnye simvoly skanera ubiraem zdes'
    # zhe: inache odin i tot zhe kod s musorom i bez nego daval raznye klyuchi.
    s = clean_code(s)
    s = re.sub(r"\s+", "", s)
    return latin_variant(s).upper()


def dm_key(code):
    """\u041a\u043b\u044e\u0447 \u0441\u0440\u0430\u0432\u043d\u0435\u043d\u0438\u044f DataMatrix (\u043f\u0430\u043c\u044f\u0442\u044c \u043d\u0430 \u043f\u043e\u0432\u0442\u043e\u0440\u044b, \u0441\u043c. \u0432\u044b\u0448\u0435)."""
    if type(code) is str:
        v = _DMKEY_MEMO.get(code)
        if v is None:
            v = _memo_put(_DMKEY_MEMO, code, _dm_key_calc(code))
        return v
    return _dm_key_calc(code)


def _bc_key_calc(code):
    """Ключ сравнения barcode стикера WB: без пробелов и ведущих разделителей (* ! =), верхний регистр.

    Нужен, потому что сканер может отдать код со звёздочкой Code39 или с '!',
    а WB API — без них. И потому что при русской раскладке латиница приходит
    кириллицей.
    """
    s = code if isinstance(code, str) else str(code or "")
    if _PLAIN_KEY.match(s):
        return s.replace(GS, "").lstrip("*!=").upper()
    # Krakozyabry BOM, perevody strok i sluzhebnye simvoly skanera ubiraem zdes'
    # zhe: inache odin i tot zhe kod s musorom i bez nego daval raznye klyuchi.
    s = clean_code(s)
    s = re.sub(r"\s+", "", s)
    return latin_variant(s).lstrip("*!=").upper()


def bc_key(code):
    """\u041a\u043b\u044e\u0447 \u0441\u0440\u0430\u0432\u043d\u0435\u043d\u0438\u044f \u0448\u0442\u0440\u0438\u0445\u043a\u043e\u0434\u0430 WB (\u043f\u0430\u043c\u044f\u0442\u044c \u043d\u0430 \u043f\u043e\u0432\u0442\u043e\u0440\u044b)."""
    if type(code) is str:
        v = _BCKEY_MEMO.get(code)
        if v is None:
            v = _memo_put(_BCKEY_MEMO, code, _bc_key_calc(code))
        return v
    return _bc_key_calc(code)
def to13(s):
    """Любой ШК/GTIN привести к 13 цифрам: GTIN-14 «04650075801234» -> «4650075801234».

    Нужно, потому что в заказе WB товар лежит как обычный ШК (13 цифр), а в коде
    маркировки GTIN записан 14 цифрами с ведущим нулём.
    """
    d = gtin_digits(s)
    return d.zfill(13)[-13:] if d else ""


# ---------------------------------------------------------------------------
# Память для разбора кодов.
#
# На базе месяца (20 тыс. пар) каждое сохранение заново разбирало ВСЮ базу:
# gtin_digits() — 1.2 млн вызовов, bc_key() — 800 тыс., dm_key() — 600 тыс.
# на десять сохранений. Строки при этом одни и те же. Держим результат разбора
# в словаре: один код разбирается один раз, сколько бы раз его ни встретили.
#
# Предел есть, чтобы за год работы память не росла бесконечно: после 300 тыс.
# разных строк словарь очищается целиком (это дешевле, чем следить за возрастом
# записей, и не влияет на правильность — просто разберём заново).
# ---------------------------------------------------------------------------
_MEMO_LIMIT = 300000
_GTIN_MEMO = {}
_DMKEY_MEMO = {}
_BCKEY_MEMO = {}


def _memo_get(cache, key):
    try:
        return cache.get(key)
    except TypeError:          # ключ не строка и не хэшируется — без памяти
        return None


def _memo_put(cache, key, val):
    try:
        if len(cache) >= _MEMO_LIMIT:
            cache.clear()
        cache[key] = val
    except TypeError:
        pass
    return val


def _gtin_digits_calc(s):
    return re.sub(r"\D", "", s or "")


def gtin_digits(s):
    """\u0422\u043e\u043b\u044c\u043a\u043e \u0446\u0438\u0444\u0440\u044b \u0448\u0442\u0440\u0438\u0445\u043a\u043e\u0434\u0430. \u041e\u0442\u0432\u0435\u0442 \u043f\u043e\u043c\u043d\u0438\u043c: \u043d\u0430 \u0431\u0430\u0437\u0435 \u043c\u0435\u0441\u044f\u0446\u0430 \u044d\u0442\u043e \u043c\u0438\u043b\u043b\u0438\u043e\u043d\u044b \u0432\u044b\u0437\u043e\u0432\u043e\u0432."""
    if type(s) is str:
        v = _GTIN_MEMO.get(s)
        if v is None:
            v = _memo_put(_GTIN_MEMO, s, _gtin_digits_calc(s))
        return v
    return _gtin_digits_calc(s)


def dm_item(code):
    """
    Ключ «это та же самая единица товара»: (GTIN, начало серийника).

    Серийник у одной единицы не меняется никогда, а сканер портит хвост кода как
    угодно: GS превращается в «?», конец обрезается, 91/92 съезжают. Поэтому берём
    не «весь серийник», а его начало — до первого испорченного символа, не длиннее
    13 знаков (13 — обычная длина серийника ЧЗ).

    Разбор здесь не свой: серийник приходит из km_split() — единственного места,
    где код делится на поля. Раньше у этой функции был свой разбор по 13-му знаку,
    и на обрезанном серийнике он затягивал «9» от следующего поля «91»: один и тот
    же КМ давал два разных ключа, и в файл уходили две строки — обрезанная и полная
    (лист 62).

    Сравнивать два ключа нужно по правилу «один — начало другого» и только когда
    один из кодов битый (см. dm_same_item): иначе можно склеить два разных товара
    одного артикула с похожими серийниками.
    """
    flat = dm_flat(code or "")
    if len(flat) < 24 or not flat.startswith("01") or not flat[2:16].isdigit():
        return ()
    if flat[16:18] != "21":
        return ()
    km = km_split(flat)
    serial = (km[1] if km else "") or ""
    if len(serial.split("?")[0].strip()) < 6:
        # Разбор не отделил серийник от соседних полей (или серийника нет вовсе):
        # берём текст сразу после «21». Иначе ключ пропадёт совсем, и один код
        # запишется в файл дважды — ровно то, от чего эта функция и заведена.
        serial = flat[18:]
    serial = serial.split("?")[0][:13].strip()
    if len(serial) < 6:
        return ()
    return (flat[2:16], serial)


def dm_ready_for_file(code):
    """Годится ли код в файл для «ДатаМатрикс». -> (да/нет, почему нет).

    В файл идёт ровно то, что печатается и уходит в «Честный ЗНАК»: один код в
    строке, поля через настоящий GS (0x1D), полный состав 01<GTIN>21<серийник>
    GS 91<4> GS 92<44>. Обрезанный, недособранный или склеенный код туда пускать
    нельзя — «ДатаМатрикс» напечатает мусор, и товар останется без КМ.

    km_check ловит не всё: например, обрезанный криптохвост он пропускает как
    «мягкое» замечание. Поэтому здесь своя строгая проверка длины и состава.
    """
    dm = dm_for_send(code or "")
    if not dm:
        return False, "пустая строка"
    hard = km_check(dm)[0]
    if hard:
        return False, hard[0]
    if GS not in dm:
        return False, "нет GS (0x1D) — Датаматрикс такой код не прочитает"
    if dm.count(GS) != 2:
        return False, "разделителей GS %d вместо 2 — код склеен" % dm.count(GS)
    f = km_split(dm)
    if not f:
        return False, "не разбирается как КМ (01…21…91…92)"
    gtin, serial, vc, tail = f
    if not (6 <= len(serial) <= 20):
        return False, "серийник %d симв. — код недобран" % len(serial)
    if len(vc) != 4:
        return False, "поле 91 — %d симв. вместо 4" % len(vc)
    if len(tail) != CRYPTO_LEN:
        return False, "криптохвост %d симв. вместо %d — код обрезан" % (len(tail), CRYPTO_LEN)
    flat = dm_flat(dm)
    want = 18 + len(serial) + 2 + len(vc) + 2 + len(tail)
    if len(flat) != want:
        return False, "лишние символы в коде (%d вместо %d)" % (len(flat), want)
    return True, ""


def dm_rank(code):
    """Насколько код хорош для печати: 2 — чистый, 1 — с мусорным символом, 0 — брак.

    Нужен, когда на одну единицу товара в базе оказались два кода: в файл должен
    уйти лучший, в каком бы порядке их ни сканировали. «Мусорный символ» — тот,
    который сканер подставляет вместо настоящего («?» вместо «&», «,» вместо «<»).
    """
    if not dm_ready_for_file(code)[0]:
        return 0
    f = km_split(dm_for_send(code))
    if not f:
        return 0
    serial = f[1]
    if any(ch in "?.," for ch in serial):
        return 1
    return 2


def dm_same_tail(a, b):
    """
    Совпал криптохвост (поле 92, 44 символа) — это точно тот же самый КМ.

    Хвост у каждого кода свой, поэтому его совпадение надёжнее серийника:
    серийник сканер может испортить подстановкой одного символа («&» → «?»).
    """
    fa, fb = km_split(dm_for_send(a)), km_split(dm_for_send(b))
    if not fa or not fb:
        return False
    ta, tb = fa[3], fb[3]
    return len(ta) == CRYPTO_LEN and ta == tb


def dm_same_item(a, b):
    """Одна ли это физическая единица товара (тот же КМ или тот же серийник)."""
    # Криптохвост проверяем первым: он не портится подстановкой символов,
    # а серийник может стать короче шести знаков и «не разобраться».
    # Но два ЧИСТЫХ кода с одинаковым хвостом и разными серийниками не склеиваем:
    # у настоящих КМ хвост свой у каждого, а похожие синтетические коды бывают
    # в проверках, и там склеивать нельзя.
    if dm_same_tail(a, b):
        if dm_rank(a) < 2 or dm_rank(b) < 2:
            return True
        # Оба кода выглядят целыми, но у одного серийник мог быть обрезан при скане:
        # тогда в ключ попала «9» от следующего AI «91». Хвост (поле 92) при этом
        # один и тот же — значит, это по-прежнему одна и та же единица товара.
        ja, jb = dm_item(a), dm_item(b)
        if ja and jb and ja[0] == jb[0]:
            for x, y in ((ja[1], jb[1]), (jb[1], ja[1])):
                if x.endswith("9") and len(x) > 6 and y.startswith(x[:-1]):
                    return True
    ia, ib = dm_item(a), dm_item(b)
    if not ia or not ib or ia[0] != ib[0]:
        return False
    short = min(len(ia[1]), len(ib[1]))
    if short < 6:
        return False
    return ia[1].startswith(ib[1]) or ib[1].startswith(ia[1])
