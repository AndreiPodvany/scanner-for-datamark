# -*- coding: utf-8 -*-
"""
HTTP-слой «Сканера WB»: страница, звуки, маршруты, сервер.

Вынесено из wb_scanner.py (лист X, F1–F2): склад, пары и команды — там, страница
и сеть — здесь. Зависимость односторонняя: wb_scanner зовёт serve_web(),
а этот модуль берёт его функции через окно `M`, заполняемое при старте сервера.
Поэтому подмена функций в тестах (wb_scanner.wb_sync) маршрутам по-прежнему видна.
"""
import io
import json
import os
import threading
import webbrowser

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

M = None            # модуль механизма (wb_scanner): заполняется в serve_web()


class Web:
    """Общее у всех запросов одного сервера: сессия, настройки, полоса и замок сети."""

    def __init__(self, sess, cfg, token, tok_err):
        self.sess = sess
        self.cfg = cfg
        self.prog = M.Progress()
        self.lock = threading.Lock()        # сетевые операции — строго по одной
        wb = None
        if token and not tok_err:
            tok_err = M.wb_api.token_problem(token)
        if token and tok_err:
            print("! ТОКЕН WB НЕ ГОДИТСЯ: %s" % tok_err)
            print("  причина показана в браузере красным; сканирование при этом работает")
        if token and not tok_err:
            wb = M.wb_api.WBClient(token, base=cfg["api"].get("base", M.wb_api.BASE))
        self.tokerr = tok_err
        self._tok = {"wb": wb}

    def wb_now(self):
        """
        Клиент WB; если токена при старте не было — ещё одна попытка его найти.

        Токен, положенный в папку уже после запуска (или в «токен» рядом с батником,
        а не с программой), раньше не подхватывался до перезапуска: человек видел
        «нет токена WB», хотя файл лежит на месте.
        """
        if self._tok["wb"] is not None:
            return self._tok["wb"]
        t, src = M.wb_api.load_token(None, M.HERE, [M.ROOT])
        if not t:
            return None
        bad = M.wb_api.token_problem(t)
        if bad:
            self.sess._say("токен WB не годится: %s — исправьте файл «%s»" % (bad, src), ok=False)
            return None
        self._tok["wb"] = M.wb_api.WBClient(
            t, base=self.cfg["api"].get("base", M.wb_api.BASE),
            min_interval=float(self.cfg["api"].get("min_interval", 0.2)))
        self.sess._say("токен WB найден: %s" % src)
        return self._tok["wb"]

    def snapshot(self, extra=None, ok=None):
        # Все поля состояния берём из sess.state() целиком, а не переписываем
        # список ключей руками. Раньше здесь перечисляли ключи по одному и
        # забыли gtin_dm и scans — страница показывала «—» в полях
        # «GTIN / серийник из DataMatrix» и «Последние сканы».
        st = dict(self.sess.state())
        table = [{"id": r.get("id"), "wb": r.get("wb"), "gtin": r.get("gtin"),
                  "dm": r.get("dm"), "updated": r.get("updated")}
                 for r in self.sess.store.rows[-30:]][::-1]
        # ok=True всегда — это была ошибка: страница красила «! ошибка» зелёным,
        # потому что цвет брался из этого поля. Теперь по умолчанию — реальный итог.
        # Сколько в коде разделителей GS (0x1D): видно, что код уйдёт в ВБ и в
        # файл ДатаМатрикс с настоящими границами полей, а не склейкой.
        st["gsn"] = M.dm_with_gs(st.get("dm") or "").count(M.GS)
        st.update({"ok": self.sess.last_ok if ok is None else ok,
                   "table": table, "tokerr": self.tokerr or "",
                   "prog": self.prog.get(), "sessfile": os.path.basename(M.session_file_path(self.cfg)),
                   "sesscount": len(self.sess.session_codes)})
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

    def busy_word(self, what):
        self.sess._say("%s: уже идёт другая операция с WB \u2014 дождитесь её окончания" % what, ok=False)

    def heavy(self, what, fn, *a, **kw):
        """Выполнить сетевую операцию, если никакая другая не идёт. -> True, если выполнили."""
        if not self.lock.acquire(False):
            self.busy_word(what)
            return False
        try:
            fn(*a, **kw)
            return True
        finally:
            self.lock.release()

    def auto_push_bg(self, rid, seq):
        """Автопуш после сохранения — в отдельном потоке, уже после ответа странице.

        Раньше он шёл прямо в обработчике /api/scan до ответа: WB с timeout=30,
        retries=4 и паузами 1/2/4/8 с держал ответ до ~165 с на один код, и
        следующий скан отправить было нельзя. Заодно строка передаётся сюда
        явно (rid, seq): поток не должен «догнать» следующее сохранение и
        отправить чужую строку.
        """
        if not ((self.cfg or {}).get("push") or {}).get("auto"):
            return
        if not rid:
            return
        if not self.lock.acquire(False):
            return                      # сейчас идёт другая операция — отправим её кнопкой
        def _run():
            try:
                M._auto_push(self.sess, self.wb_now(), self.cfg, rid=rid, seq=seq)
            except Exception as e:
                try:
                    self.sess._say("автоотправка в WB не удалась: %s" % e, ok=False)
                except Exception:
                    pass
            finally:
                self.lock.release()
        threading.Thread(target=_run, name="wb-auto-push", daemon=True).start()


class Handler(BaseHTTPRequestHandler):
    # Недосланный запрос (обрыв сети, зависшая вкладка) не должен держать поток вечно.
    timeout = 30
    # Таблица маршрутов: путь -> имя метода. Данные, а не лес из if.
    ROUTES = {
        "/api/scan": "_route_scan",
        "/api/export": "_route_export",
        "/api/del_last": "_route_del_last",
        "/api/clear_all": "_route_clear_all",
        "/api/edit_off": "_route_edit_off",
        "/api/wb_sync": "_route_wb_sync",
        "/api/wb_status": "_route_wb_status",
        "/api/audit": "_route_audit",
        "/api/fill": "_route_fill",
        "/api/restore_lost": "_route_restore_lost",
        "/api/fill_stop": "_route_fill_stop",
        "/api/unset": "_route_unset",
        "/api/archive_used": "_route_archive_used",
        "/api/archive_report": "_route_archive_report",
        "/api/wb_push": "_route_wb_push",
        "/api/stop": "_route_stop",
        "/api/save": "_route_save",
    }
    GET_ROUTES = {"/": "_get_page", "/index.html": "_get_page", "/api/state": "_get_state"}

    @property
    def web(self):
        return self.server.web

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

    def _get_page(self):
        web = self.web
        return self._send(200, M.page_html(M._js_embed(web.snapshot())),
                          "text/html; charset=utf-8")

    def _get_state(self):
        web = self.web
        return self._send(200, json.dumps(web.snapshot()))

    def do_GET(self):
        web = self.web
        if M._foreign_request(self.headers, self.server.server_address[1]):
            return self._send(403, json.dumps({"ok": False, "err": "чужой Host/Origin"}))
        u = urlparse(self.path)
        route = self.GET_ROUTES.get(u.path)
        if route is not None:
            return getattr(self, route)()
        if u.path.startswith("/snd/"):
            key = u.path[5:].split(".")[0].strip().lower()
            # Лист P: ключ берём только из закрытого списка _sound_names(cfg);
            # путь к файлу из запроса не используется — только из настроек.
            names = M._sound_names(web.cfg)
            if key in names:
                fname = names[key]
                path = fname if os.path.isabs(fname) else os.path.join(M.sound_dir(web.cfg), fname)
                try:
                    with io.open(path, "rb") as f:
                        body = f.read()
                except (OSError, IOError):
                    body = b""
                if body:
                    ext = os.path.splitext(path)[1].lower()
                    return self._send(200, body, M.SOUND_CTYPE.get(ext, "application/octet-stream"))
            return self._send(404, "{}")
        self._send(404, "{}")

    def do_POST(self):
        web = self.web
        if M._foreign_request(self.headers, self.server.server_address[1], post=True):
            return self._send(403, json.dumps({"ok": False, "err": "чужой Host/Origin"}))
        u = urlparse(self.path)
        try:
            n = int((self.headers.get("Content-Length") or "0").strip())
        except ValueError:
            n = -1
        if n < 0 or n > M.MAX_BODY:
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
        route = self.ROUTES.get(u.path)
        if route is None:
            return self._send(404, "{}")
        try:
            return getattr(self, route)(payload)
        except Exception as e:
            web.sess._say("ошибка: %s — повторите действие, если повторяется — "
                                   "перезапустите программу" % e, ok=False)
            return self._send(200, json.dumps(web.snapshot(ok=False)))

    def _route_scan(self, payload):
        web = self.web
        code = payload.get("code", "")
        if code is None:
            code = ""
        snd = ""
        with web.sess.lock:                     # RLock: feed_many берёт тот же
            try:
                web.sess.fb.last_key = ""       # чей звук — считаем только этот скан
            except Exception:
                pass
            if not isinstance(code, str):
                web.sess._say("скан пришёл не текстом (%s) — отсканируйте код ещё раз"
                          % type(code).__name__, ok=False)
                snd = web.sess.fb.last_key or snd
            else:
                snd = M._web_sound(web.sess, code)   # до feed_many: он дописывает код в bcodes
                web.sess.feed_many(code)
                snd = web.sess.fb.last_key or snd
        # Автоотправка — в фоне и строго за ту строку, которую только что сохранили.
        web.auto_push_bg(web.sess.store.last_saved_id, web.sess.saved_seq)
        return self._send(200, json.dumps(web.snapshot(extra={"snd": snd})))

    def _route_export(self, payload):
        web = self.web
        p = web.sess.export_now(lambda m: web.sess._say(m, ok=False))
        if p:
            web.sess._say("экспорт: %s, %s" % (os.path.basename(p[0]), os.path.basename(p[1])))
        return self._send(200, json.dumps(web.snapshot()))

    def _route_del_last(self, payload):
        web = self.web
        web.sess._command("del_last")
        return self._send(200, json.dumps(web.snapshot()))

    def _route_clear_all(self, payload):
        web = self.web
        web.sess._command("clear_all")
        return self._send(200, json.dumps(web.snapshot()))

    def _route_edit_off(self, payload):
        web = self.web
        # Лист 51: выйти из правки, ничего не записав. Отдельным маршрутом, а не
        # через /api/scan: в поле может лежать недоделанная пара, и сканировать
        # служебный код ради выхода человек не должен.
        web.sess._command("edit_off")
        return self._send(200, json.dumps(web.snapshot()))

    def _route_wb_sync(self, payload):
        web = self.web
        if not web.lock.acquire(False):
            web.busy_word("загрузка")
        elif not web.prog.claim():
            web.lock.release()
            web.sess._say("загрузка уже идёт — смотрите полосу сверху", ok=False)
        else:
            try:
                M.wb_sync(web.sess, web.wb_now(), prog=web.prog)
            except M.wb_api.WBError as e:
                # Без этого исключение уходило из do_POST: браузер видел
                # оборванный запрос, полоса «загрузка» висела, человек
                # не понимал, что случилось.
                web.sess._say("WB не ответил: %s — проверьте интернет и повторите" % e,
                          ok=False)
                web.prog.finish(False, "нет связи с WB: %s" % e)
            except Exception as e:      # noqa: BLE001
                web.sess._say("загрузка прервана: %s" % e, ok=False)
                web.prog.finish(False, "загрузка прервана: %s" % e)
            finally:
                web.prog.release()
                web.lock.release()
        return self._send(200, json.dumps(web.snapshot()))

    def _route_wb_status(self, payload):
        web = self.web
        web.heavy("статусы WB", M.wb_status_check, web.sess, web.wb_now())
        return self._send(200, json.dumps(web.snapshot()))

    def _route_audit(self, payload):
        web = self.web
        web.heavy("сверка", M.wb_audit, web.sess, web.wb_now(), payload.get("supply") or None)
        return self._send(200, json.dumps(web.snapshot()))

    def _route_fill(self, payload):
        web = self.web
        web.heavy("добивка", M.wb_fill_start, web.sess, web.wb_now(), payload.get("supply") or None)
        return self._send(200, json.dumps(web.snapshot()))

    def _route_restore_lost(self, payload):
        web = self.web
        web.sess._command("restore_lost")
        return self._send(200, json.dumps(web.snapshot()))

    def _route_fill_stop(self, payload):
        web = self.web
        web.sess.fill = None
        web.sess._say("добивка остановлена")
        return self._send(200, json.dumps(web.snapshot()))

    def _route_unset(self, payload):
        web = self.web
        web.heavy("снятие кода", M.wb_unset_sgtin, web.sess, web.wb_now(), payload.get("oid"))
        return self._send(200, json.dumps(web.snapshot()))

    def _route_archive_used(self, payload):
        web = self.web
        web.heavy("архив по WB", M.wb_archive_used, web.sess, web.wb_now())
        return self._send(200, json.dumps(web.snapshot()))

    def _route_archive_report(self, payload):
        web = self.web
        M.wb_archive_report(web.sess)
        return self._send(200, json.dumps(web.snapshot()))

    def _route_wb_push(self, payload):
        web = self.web
        web.heavy("отправка в WB", M.wb_push_with_restore, web.sess, web.wb_now())
        return self._send(200, json.dumps(web.snapshot()))

    def _route_stop(self, payload):
        web = self.web
        self._send(200, json.dumps(web.snapshot(extra={"stopped": True})))
        threading.Timer(0.3, lambda: threading.Thread(
            target=self.server.shutdown, daemon=True).start()).start()
        return

    def _route_save(self, payload):
        web = self.web
        web.sess._command("save")
        web.auto_push_bg(web.sess.store.last_saved_id, web.sess.saved_seq)
        return self._send(200, json.dumps(web.snapshot()))


def serve_web(sess, cfg, token, tok_err="", tsrc="", open_browser=True):
    """Поднять страницу сканера на порту из config.json (web.host / web.port).

    open_browser=False — не открывать окно: так сервер поднимают тесты.
    """
    global M
    if M is None:
        import wb_scanner          # он сам импортирует нас сверху: берём модуль в момент вызова
        M = wb_scanner
    try:
        M.ensure_restore_dir(cfg)
    except Exception:
        pass
    try:
        M.ensure_sounds(cfg)          # Лист 49: файлы звуков должны быть до первой страницы
    except Exception:
        pass
    web = Web(sess, cfg, token, tok_err)

    _web = cfg.get("web") if isinstance(cfg.get("web"), dict) else {}
    host = M._as_str_host(_web.get("host"))
    port = M._as_int(_web.get("port"), 8765, 1, 65535)
    try:
        srv = ThreadingHTTPServer((host, port), Handler)
        srv.web = web
    except OSError as e:
        print("\n  НЕ УДАЛОСЬ ЗАНЯТЬ %s:%d  (%s)" % (host, port, e))
        print("  Скорее всего это окно уже запущено. Закройте его или смените порт")
        print("  в config.json → \"web\": {\"port\": 8766}.\n")
        return 1
    def _start_sync():
        """Первый запрос в WB — сразу после старта, ещё до того, как откроется окно."""
        try:
            if not web.prog.claim():
                return
            M.wb_sync(sess, web.wb_now(), prog=web.prog)
        except Exception as e:
            web.prog.finish(False, "ошибка загрузки: %s" % e)
            try:
                sess._say("WB: ошибка загрузки — %s" % e, ok=False)
            except Exception:
                pass
        finally:
            web.prog.release()
        try:
            sess._update_session_file()
        except Exception:
            pass

    _w0 = web.wb_now()
    if _w0 and cfg.get("autosync", True):
        threading.Thread(target=_start_sync, name="wb-start-sync", daemon=True).start()
    elif _w0:
        # Токен на месте, но автоподгрузка выключена в config.json. Раньше и в этом случае
        # писали «нет токена WB», и человек шёл проверять файл, который в порядке.
        web.prog.finish(False, "автоподгрузка заказов выключена (autosync: false) — нажмите "
                           "«подгрузить новые коды», задания загрузятся")
        sess._say("автоподгрузка заказов выключена — нажмите «подгрузить новые коды»", ok=False)
    else:
        web.prog.finish(False, "нет токена WB — положите «токен вб.txt» в папку «токен» рядом "
                           "с программой, сканирование работает и без него")
    url = "http://%s:%d/" % (host, port)
    print("Веб-интерфейс: %s  (Ctrl+C в этом окне — стоп)" % url)
    if open_browser:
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
        M._persist_on_exit(sess)
    print("\nсканер остановлен. данные: %s" % M.DATA)
    return 0
