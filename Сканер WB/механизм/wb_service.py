# -*- coding: utf-8 -*-
"""
wb_service.py — служебные команды для батников. Основной код не меняется:
здесь только вызовы того, что уже есть в wb_scanner.py / wb_api.py / wb_km.py.

    python wb_service.py alias   — связать товар: QR заказа WB + DataMatrix -> config.json
    python wb_service.py clean   — убрать пары прошлых смен (архив в data/сессии)

alias (батник «ДОБАВИТЬ-СВЯЗКУ.bat», лежит в папке механизм):
  1. Сканируете QR / штрихкод ЗАКАЗА WB (то, что читает сканер на стикере WB:
     номер заказа цифрами или barcode стикера вида «Dg6Du+lR»).
     ШК товара (13 цифр) сканировать НЕ надо — сканер его не читает.
  2. По WB API смотрим, какой товар в этом заказе (состав заказа: skus / GTIN).
  3. Сканируете DataMatrix (01<GTIN>21<серийник>…).
  4. Если GTIN из DataMatrix не равен ШК товара из заказа — насильно пишем
     связку в config.json -> "aliases": {"<ШК товара>": "<GTIN DataMatrix>"}.

Связка нужна, когда товар заведён в WB двумя карточками (старый ШК и новый GTIN):
DataMatrix несёт НОВЫЙ GTIN, а заказ приходит по СТАРОЙ карточке.
"""
import os
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

CFG_NAME = "config.json"


def _stdout_safe():
    """Чужой кодек консоли не должен ронять служебную команду (как в wb_scanner.main)."""
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(errors="replace")
            except Exception:
                pass


def _out(text=""):
    try:
        sys.stdout.write(text + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _read(prompt):
    """Одна строка со сканера (он же клавиатура). Пустая строка — конец ввода."""
    try:
        sys.stdout.write(prompt)
        sys.stdout.flush()
    except Exception:
        pass
    try:
        line = sys.stdin.readline()
    except Exception:
        return ""
    if not line:
        return ""
    return line.strip()


def _lock_busy(W):
    """Сканер уже запущен и держит замок data/wb_scanner.lock?"""
    try:
        import wb_lock
    except ImportError:
        return False
    path = os.path.join(W.DATA, "wb_scanner.lock")
    try:
        lock = wb_lock.acquire(path, wait=0.2)
    except wb_lock.AlreadyRunning:
        return True
    except Exception:
        return False
    try:
        lock.release()
    except Exception:
        pass
    return False


def _row_day(row):
    """Дата строки пары (ГГГГ-ММ-ДД) или пустая строка."""
    for key in ("updated", "created"):
        v = str((row or {}).get(key) or "").strip()
        if v:
            return v[:10]
    return ""


# ---------------------------------------------------------------------------
# clean — пары прошлых смен
# ---------------------------------------------------------------------------
def cmd_clean():
    """
    Убрать пары прошлых смен перед запуском сканера.

    Строки сегодняшнего дня остаются: перезапуск среди дня работу не теряет.
    Вчерашние строки уходят в data/сессии (тот же вид архива, что у кнопки
    «очистить список пар»), затем список и pairs.csv / pairs.tsv перезаписываются.

    Зачем: вчерашние пары оставались в списке, их заказы уже не «на сборке»,
    и отправка в WB на них спотыкалась — за смену не уходило ничего.
    Выключить: "clear_prev_on_start": false в config.json.
    """
    import wb_scanner as W
    if _lock_busy(W):
        _out("сканер уже запущен — пары прошлых смен не трогаю")
        return 0
    cfg = W.load_cfg()
    if cfg.get("clear_prev_on_start") is False:
        return 0
    try:
        store = W.Store()
    except Exception as e:                    # noqa: BLE001 — файл может быть битым/занятым
        # Парную базу читает основной код: на битом pairs.json он поднимает CorruptFile.
        # Здесь не падаем трейсбеком: пары прошлых смен — не то, ради чего стоит
        # оставлять человека с красным экраном; испорченная копия уже отложена рядом.
        _out("! пары прошлых смен: pairs.json не читается (%s) — не чищу, чтобы не потерять" % e)
        return 0
    today = time.strftime("%Y-%m-%d")
    rows = store.rows_snapshot()
    old = [r for r in rows if _row_day(r) and _row_day(r) < today]
    if not old:
        return 0
    arch = ""
    try:
        folder = W.session_archive_dir()
        os.makedirs(folder, exist_ok=True)
        base = "пары_до_очистки_" + time.strftime("%Y-%m-%d_%H-%M-%S")
        path = os.path.join(folder, base + ".json")
        n = 1
        while os.path.exists(path):
            path = os.path.join(folder, "%s_%d.json" % (base, n))
            n += 1
        W.atomic_write_json(path, {"at": W.now(), "count": len(old), "rows": old},
                            pretty=False)
        arch = path
    except Exception as e:
        _out("! пары прошлых смен: архив не записан (%s) — не чищу, чтобы не потерять" % e)
        return 0
    keep = [r for r in rows if not (_row_day(r) and _row_day(r) < today)]
    store.rows = keep
    store.last_saved_id = None
    store.dirty = True
    try:
        store.flush()
    except Exception as e:
        _out("! пары прошлых смен: не смог записать pairs.json (%s)" % e)
        return 0
    try:
        W.export_quiet(store, None, keep)
    except Exception:
        pass
    _out("пары прошлых смен убраны: %d, осталось %d (архив: data/сессии/%s)"
         % (len(old), len(keep), os.path.basename(arch)))
    return 0


# ---------------------------------------------------------------------------
# alias — связка: QR заказа WB -> товар по API -> ШК товара -> GTIN из DataMatrix
# ---------------------------------------------------------------------------
def _make_wb(W):
    """Клиент WB API по токену программы (механизм\\токен\\...). -> (клиент|None, почему)."""
    import wb_api
    root = getattr(W, "ROOT", None) or os.path.dirname(HERE)
    token, tsrc = wb_api.load_token(None, HERE, [root])
    if not token:
        return None, ("нет токена WB: файл механизм\\токен\\токен вб.txt пуст или не найден — "
                      "без WB API неизвестно, какой товар в заказе")
    why = wb_api.token_problem(token)
    if why:
        return None, "токен WB не годится: %s (%s)" % (why, tsrc)
    cfg = W.load_cfg()
    api = cfg.get("api") or {}
    try:
        min_interval = float(api.get("min_interval", 0.2))
    except (TypeError, ValueError):
        min_interval = 0.2
    return wb_api.WBClient(token, base=(api.get("base") or wb_api.BASE),
                           min_interval=min_interval), ""


class _WbOrders:
    """
    Заказы WB и их товары. Список заказов берём один раз на весь сеанс батника.

    Какой товар в заказе — берём у WB (состав заказа: skus; если пусто — meta/gtin),
    а не из своей базы: база могла устареть или быть пустой.
    """

    def __init__(self, W, wb, log=None):
        self.W = W
        self.wb = wb
        self.log = log or (lambda *a: None)
        self.orders = []
        self.by_id = {}          # str(orderId) -> заказ из WB
        self._bcs = None         # bc_key(штрихкод стикера) -> str(orderId)
        self._parts = None       # часть номера заказа (partA/partB) -> str(orderId)
        self._own = None         # своя база: bc_key(штрихкод) -> str(orderId)

    def load(self):
        self.orders = self.wb.get_orders() or []
        for o in self.orders:
            if not isinstance(o, dict):
                continue
            oid = self.W.oid_int(o.get("id"))
            if oid is None:
                continue
            self.by_id[str(oid)] = o
        return len(self.by_id)

    def _own_map(self):
        """Своя база уже знает часть штрихкодов стикеров (её наполняет синхронизация)."""
        if self._own is None:
            import wb_km
            self._own = {}
            try:
                for bc, oid in (self.W.Store().bcodes or {}).items():
                    if oid:
                        k = wb_km.bc_key(bc)
                        if k:
                            self._own.setdefault(k, str(oid))
            except Exception:
                pass
        return self._own

    def _stickers(self):
        """
        Стикеры заказов: {orderId: {...}}. WB отдаёт их только по заказам «на сборке»
        (confirm), поэтому сначала спрашиваем статусы. Свою базу (data/pairs.json ->
        bcodes) используем как быстрый путь, но товар всё равно берём из API-заказа.
        """
        if self._bcs is not None:
            return self._bcs, self._parts
        import wb_km
        self._bcs = dict(self._own_map())
        self._parts = {}
        ids = [int(x) for x in self.by_id if str(x).isdigit()]
        if not ids:
            return self._bcs, self._parts
        ready = ids
        try:
            sts = self.wb.get_statuses(ids) or {}
        except Exception:
            sts = {}
        if sts:
            conf = [i for i in ids
                    if (sts.get(i) or {}).get("supplierStatus", "confirm") == "confirm"]
            if conf:
                ready = conf
        try:
            st = self.wb.get_stickers(ready) or {}
        except Exception as e:
            self.log("стикеры WB не получены: %s" % e)
            return self._bcs, self._parts
        for oid, s in (st or {}).items():
            if not isinstance(s, dict):
                continue
            bc = s.get("barcode")
            if bc:
                k = wb_km.bc_key(bc)
                if k:
                    self._bcs[k] = str(oid)
            pa = str(s.get("partA") or "").strip()
            pb = str(s.get("partB") or "").strip()
            for cand in (pa, pb, pa + pb):
                if cand:
                    self._parts[cand] = str(oid)
        return self._bcs, self._parts

    def find(self, code):
        """
        Код со сканера (QR / штрихкод заказа WB) -> (orderId|None, заказ|None, почему).
        Принимаем: номер заказа цифрами (id заказа) и штрихкод стикера («Dg6Du+lR»).
        """
        import wb_km
        val = wb_km.clean_code(code or "").strip()
        if not val:
            return None, None, "пустой код"
        if val.isdigit():
            num = str(int(val)) if len(val) <= 18 else val
            if num in self.by_id:
                return int(num), self.by_id[num], ""
            # номер могли отсканировать куском стикера (partA/partB) — это короткие числа
            if len(val) <= 7:
                bcs, parts = self._stickers()
                oid = parts.get(val) or parts.get(num)
                if oid and oid in self.by_id:
                    return int(oid), self.by_id[oid], ""
            return None, None, ("номера %s нет среди заказов WB за месяц "
                                "(заказ старше месяца или не ваш)" % val)
        k = wb_km.bc_key(val)
        if k:
            oid = self._own_map().get(k)
            if oid and oid in self.by_id:
                return int(oid), self.by_id[oid], ""
            bcs, parts = self._stickers()
            oid = bcs.get(k)
            if oid and oid in self.by_id:
                return int(oid), self.by_id[oid], ""
        return None, None, "не нашёл заказ WB с таким кодом среди заказов за месяц"

    def barcodes(self, oid, order):
        """ШК товара (13 цифр) из заказа WB: состав заказа, если пусто — meta."""
        import wb_km
        out = []
        for s in ((order or {}).get("skus") or []):
            d = wb_km.to13(s)
            if d and d not in out:
                out.append(d)
        if out:
            return out
        try:
            meta = self.wb.get_meta(oid) or {}
        except Exception:
            meta = {}
        for key in ("skus", "gtin", "sgtin"):
            v = meta.get(key)
            seq = v if isinstance(v, (list, tuple)) else [v]
            for x in seq:
                raw = str(x or "")
                if key == "sgtin":
                    raw = wb_km.dm_gtin(wb_km.clean_code(raw)) or ""
                if len(wb_km.gtin_digits(raw)) not in (8, 12, 13, 14):
                    continue
                d = wb_km.to13(raw)
                if d and d not in out:
                    out.append(d)
        return out


def _read_alias_gtin(W, cfg, line):
    """GTIN из отсканированного DataMatrix (13 цифр) или пустая строка."""
    import wb_km
    kind, val, meta = W.classify(line, cfg)
    g = ""
    if kind == "D":
        g = meta.get("gtin") or wb_km.dm_gtin(val)
    else:
        g = wb_km.dm_gtin(wb_km.clean_code(line))
    return wb_km.to13(g) if g else ""


def cmd_alias():
    """
    Связка товаров: QR заказа WB + DataMatrix -> config.json -> "aliases".

    ШК товара сканером не читаем: этот код берём из заказа WB через WB API.
    """
    import wb_scanner as W
    cfg_path = os.path.join(HERE, CFG_NAME)
    if _lock_busy(W):
        _out("сканер сейчас запущен — связку не записываю.")
        _out("Закройте окно сканера и запустите этот батник снова.")
        return 1
    _out("Связка товаров: QR заказа WB + DataMatrix -> config.json (aliases)")
    _out("1) отсканируйте QR/штрихкод заказа WB со стикера, 2) DataMatrix.")
    _out("ШК товара сканировать не нужно: какой это товар, узнаём по заказу через WB API.")
    _out("Пустая строка — выход.")
    _out("")
    wb, why = _make_wb(W)
    if wb is None:
        _out("! " + why)
        return 1
    src = _WbOrders(W, wb, log=_out)
    _out("беру заказы из WB…")
    try:
        n = src.load()
    except Exception as e:
        _out("! WB API не ответил: %s" % e)
        _out("  Проверьте интернет и токен WB, затем запустите батник снова.")
        return 1
    _out("заказов из WB: %d" % n)
    if not n:
        _out("! WB не прислал ни одного заказа — связку делать не по чему.")
        return 1
    _out("")
    cfg = W.load_cfg()
    written = 0
    while True:
        code = _read("QR/код заказа WB: ")
        if not code:
            break
        kind, val, meta = W.classify(code, cfg)
        if kind == "D":
            _out("  это DataMatrix — сначала отсканируйте QR/штрихкод заказа WB, "
                 "потом DataMatrix.")
            continue
        if kind == "G" and val.isdigit() and str(int(val)) in src.by_id:
            kind = "W"          # это не ШК товара, а номер заказа из 13 цифр — бывает
        if kind == "G":
            _out("  это штрихкод товара (%s), а не заказ; его сканировать не нужно — "
                 "нужен QR/штрихкод заказа WB со стикера." % val)
            continue
        if kind == "S":
            _out("  служебный код (поставка / SSCC / телефон) — нужен QR/штрихкод заказа WB.")
            continue
        if kind != "W":
            _out("  не разобрал код: %r — нужен QR/штрихкод заказа WB." % (code[:40],))
            continue
        try:
            oid, order, why = src.find(val)
        except Exception as e:                        # noqa: BLE001 — сеть бывает разной
            _out("  WB API: %s — пропускаю." % e)
            continue
        if not oid:
            _out("  %s" % (why or "заказ не найден"))
            continue
        skus = src.barcodes(oid, order)
        art = str((order or {}).get("article") or "").strip()
        _out("  заказ %s%s: ШК товара %s" % (oid, (" («%s»)" % art) if art else "",
                                            ", ".join(skus) if skus else "WB не прислал"))
        if not skus:
            _out("  WB не отдал ШК товара по этому заказу — связку не делаю.")
            continue
        dm = _read("DataMatrix: ")
        if not dm:
            _out("  DataMatrix не отсканирован — пропускаю.")
            continue
        gtin = _read_alias_gtin(W, cfg, dm)
        if not gtin:
            _out("  в DataMatrix не найден GTIN (01<14 цифр>) — пропускаю: %r" % dm[:40])
            continue
        if gtin in skus:
            _out("  ШК товара и GTIN совпадают (%s) — связка не нужна." % gtin)
            continue
        if len(skus) > 1:
            _out("  в заказе несколько товаров:")
            for i, s in enumerate(skus, 1):
                _out("    %d) %s" % (i, s))
            pick = _read("  какой ШК относится к этому DataMatrix? номер (Enter — пропустить): ")
            if not pick:
                continue
            if pick.isdigit() and 1 <= int(pick) <= len(skus):
                sku = skus[int(pick) - 1]
            else:
                cand = [s for s in skus if s == pick.strip()]
                if not cand:
                    _out("  непонятный выбор (%r) — пропускаю." % pick[:20])
                    continue
                sku = cand[0]
        else:
            sku = skus[0]
        try:
            cf = W.read_json(cfg_path, {}, strict=True)
        except W.CorruptFile:
            _out("  config.json не читается (испорчен) — связку не пишу.")
            return 1
        if not isinstance(cf, dict):
            _out("  config.json не словарь — связку не пишу.")
            return 1
        aliases = cf.get("aliases")
        if not isinstance(aliases, dict):
            aliases = {}
        was = aliases.get(sku)
        aliases[sku] = gtin
        cf["aliases"] = aliases
        try:
            W.atomic_write_json(cfg_path, cf)
        except Exception as e:
            _out("  не смог записать config.json: %s" % e)
            return 1
        if was == gtin:
            _out("  уже было: ШК %s -> GTIN %s" % (sku, gtin))
        elif was:
            _out("  заменено: ШК %s -> GTIN %s (было %s)" % (sku, gtin, was))
        else:
            _out("  записано: ШК товара %s -> GTIN DataMatrix %s" % (sku, gtin))
        written += 1
        _out("  заработает после перезапуска сканера (закройте окно и снова ЗАПУСК.bat).")
        _out("")
    if written:
        _out("готово: связок записано %d (config.json -> aliases)." % written)
    else:
        _out("ничего не записано.")
    return 0


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    _stdout_safe()
    cmd = (argv[0] if argv else "").strip().lower()
    if cmd == "alias":
        return cmd_alias()
    if cmd == "clean":
        return cmd_clean()
    _out("wb_service.py alias|clean")
    return 2


if __name__ == "__main__":
    sys.exit(main())
