"""
wb_api.py — тонкий клиент Wildberries FBS API (marketplace-api.wildberries.ru).

Только стандартная библиотека Python 3.8+. Никаких pip install.

Проверено по документации (dev.wildberries.ru / зеркало dev.wildberries.cn),
раздел «FBS Assembly Orders / FBS Supplies / FBS Metadata»:

  GET    /api/v3/orders/new                                новые сборочные задания
  GET    /api/v3/orders?limit=&next=&dateFrom=&dateTo=     заказы (по 30 дней на запрос)
  POST   /api/v3/orders/status        {"orders":[id,...]}  статусы (до 1000 id)
  POST   /api/v3/orders/stickers?type=png&width=58&height=40
                                      {"orders":[id,...]}  стикеры (до 100 id, только confirm)
  GET    /api/v3/orders/{orderId}/meta                     какие метки допустимы для заказа
  PUT    /api/v3/orders/{orderId}/meta/sgtin  {"sgtins":["<DataMatrix>"]}   привязка ЧЗ
  POST   /api/v3/supplies             {"name":"..."}       создать поставку -> {"id":"WB-GI-..."}
  PATCH  /api/v3/supplies/{supplyId}/orders/{orderId}      добавить заказ в поставку
                                                           (= переводит new -> confirm!)
  PATCH  /api/marketplace/v3/supplies/{supplyId}/orders    {"orderIds":[...]} пакетом
  GET    /api/marketplace/v3/supplies/{supplyId}/order-ids заказы поставки
  PATCH  /api/v3/supplies/{supplyId}/deliver               поставка в доставку (complete)
  GET    /api/v3/supplies/{supplyId}/barcode?type=png      QR поставки

Ключевые грабли:
  * В теле /api/v3/orders/stickers поле называется "orders", НЕ "orderIds".
  * Не больше 100 id за раз в стикерах, не больше 1000 в /orders/status.
  * Стикеры отдаются ТОЛЬКО для заказов в статусе confirm. Пока заказ new —
    вернётся пусто, даже если запрос формально корректный.
  * type/width/height в стикерах — это query-параметры, а не тело.
  * Авторизация: заголовок Authorization: <токен> (без "Bearer"), категория «Маркетплейс».
"""
import base64
import io
import json
import os
import socket
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
BASE = "https://marketplace-api.wildberries.ru"
BASE_SANDBOX = "https://marketplace-api-sandbox.wildberries.ru"
class WBError(Exception):
    def __init__(self, status, url, body, payload=None):
        self.status = status
        self.url = url
        self.body = body
        self.payload = payload
        super().__init__("HTTP %s %s -> %s" % (status, url, (body or "")[:500]))
def _chunks(seq, n):
    n = max(1, int(n))
    for i in range(0, len(seq), n):
        yield seq[i:i + n]
def _sticker_looks_ok(blob, fmt="png"):
    """Похоже ли тело ответа на настоящий стикер, а не на страницу ошибки.

    WB (и любой прокси/антивирус по дороге) может ответить 200 и положить в
    base64 пустое тело или HTML. Такой «стикер» нельзя ни сохранять, ни печатать.
    """
    if not blob:
        return False
    if fmt == "png":
        return blob[:8] == b"\x89PNG\r\n\x1a\n" and b"IEND" in blob[-64:]
    if fmt == "svg":
        return b"<svg" in blob[:4096].lower()
    head = blob[:64].lstrip(b"\r\n\t ")
    return head.startswith(b"^XA") or head.startswith(b"^FO") or head.startswith(b"^PW")


# ---------------------------------------------------------------------------
# WB обслуживает привязку кодов по-разному: старый FBS ждёт PUT на
# /api/v3/orders/{id}/meta/sgtin, новые DBW — POST пачкой. Попал не в тот
# способ — ответ приходит невнятный: «409» с вложенным «405 Method Not Allowed»,
# и выглядит так, будто виноват код со стикера. Поэтому пробуем по очереди, а
# рабочий вариант запоминаем в data/api_ways.json — дальше начинаем сразу с него.
WAYS_FILE = None      # ставит wb_scanner: <папка данных>/api_ways.json
_WAYS = None


def _ways_load():
    global _WAYS
    if _WAYS is not None:
        return _WAYS
    _WAYS = {}
    if WAYS_FILE:
        try:
            with io.open(WAYS_FILE, encoding="utf-8") as f:
                _WAYS = json.load(f) or {}
        except (OSError, ValueError):
            _WAYS = {}
    return _WAYS


def _ways_remember(kind, idx):
    w = _ways_load()
    if str(w.get(kind)) == str(idx):
        return
    w[kind] = int(idx)
    if not WAYS_FILE:
        return
    try:
        d = os.path.dirname(WAYS_FILE)
        if d:
            os.makedirs(d, exist_ok=True)
        tmp = WAYS_FILE + ".tmp"
        with io.open(tmp, "w", encoding="utf-8") as f:
            json.dump(w, f, ensure_ascii=False)
        os.replace(tmp, WAYS_FILE)
    except OSError:
        pass


def _ways_order(kind, ways):
    """Порядок попыток: сначала тот способ, что уже срабатывал."""
    try:
        i = int(_ways_load().get(kind, -1))
    except (TypeError, ValueError):
        i = -1
    if 0 <= i < len(ways):
        return [ways[i]] + [x for j, x in enumerate(ways) if j != i]
    return list(ways)


def _other_way_may_help(e):
    """Это «не туда постучались» (стоит пробовать иначе) или настоящий отказ?"""
    st = getattr(e, "status", 0) or 0
    if st in (401, 403, 429, 0) or st >= 500:
        return False                  # токен/лимит/WB лежит — другой адрес не поможет
    body = (getattr(e, "body", "") or "").lower()
    if st in (404, 405):
        return True
    if "method not allowed" in body or '"status":405' in body.replace(" ", ""):
        return True
    return False


def _meta_sgtins(r):
    """Вытащить список кодов маркировки из ответа WB любой формы."""
    out = []

    def walk(node, depth=0):
        if depth > 4:
            return
        if isinstance(node, dict):
            for k, v in node.items():
                if str(k).lower() in ("sgtin", "sgtins", "sgtinlist"):
                    if isinstance(v, dict):
                        val = v.get("value", v.get("values"))
                        if isinstance(val, list):
                            out.extend(str(x) for x in val if str(x))
                        elif isinstance(val, str) and val:
                            out.append(val)
                    elif isinstance(v, list):
                        out.extend(str(x) for x in v if str(x))
                    elif isinstance(v, str) and v:
                        out.append(v)
                else:
                    walk(v, depth + 1)
        elif isinstance(node, list):
            for x in node[:50]:
                walk(x, depth + 1)

    walk(r)
    seen, uniq = set(), []
    for c in out:
        if c not in seen:
            seen.add(c)
            uniq.append(c)
    return uniq


class WBClient:
    ""
    def __init__(self, token, base=BASE, timeout=30, retries=4, verbose=False,
                 min_interval=0.0):
        token = (token or "").strip()
        if token.lower().startswith("authorization:"):
            token = token.split(":", 1)[1].strip()
        if token.lower().startswith("bearer "):
            token = token[7:].strip()
        why = token_problem(token) if token else ""
        if why:
            raise ValueError("токен WB не годится: %s" % why)
        self.token = token
        self.base = base.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.verbose = verbose
        self.min_interval = max(0.0, float(min_interval or 0))
        self._last_request_ts = 0.0
        self._ctx = ssl.create_default_context()
    def _log(self, *a):
        if self.verbose:
            print("[api]", *a)
    def request(self, method, path, query=None, body=None, raw=False):
        if self.min_interval:
            wait = self.min_interval - (time.time() - self._last_request_ts)
            if wait > 0:
                time.sleep(wait)
        self._last_request_ts = time.time()
        url = self.base + path
        if query:
            q = {k: v for k, v in query.items() if v is not None}
            if q:
                url += "?" + urllib.parse.urlencode(q)
        data = None
        headers = {
            "Authorization": self.token,
            "Accept": "application/json",
            "User-Agent": "wb-scanner/1.0",
        }
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        elif method in ("POST", "PUT", "PATCH") and path.endswith("/deliver"):
            data = b""
        last = None
        for attempt in range(self.retries + 1):
            req = urllib.request.Request(url, data=data, headers=headers, method=method)
            try:
                self._log(method, url)
                with urllib.request.urlopen(req, timeout=self.timeout, context=self._ctx) as r:
                    payload = r.read()
                    if raw:
                        return payload
                    if not payload:
                        return None
                    return json.loads(payload.decode("utf-8"))
            except urllib.error.HTTPError as e:
                payload = e.read() or b""
                try:
                    parsed = json.loads(payload.decode("utf-8"))
                except Exception:
                    parsed = None
                last = WBError(e.code, url, payload.decode("utf-8", "replace"), parsed)
                if e.code in (429, 500, 502, 503, 504) and attempt < self.retries:
                    wait = self._retry_after(e) or min(30, 2 ** attempt)
                    self._log("retry in", wait, "s:", last)
                    time.sleep(wait)
                    continue
                raise last
            except (urllib.error.URLError, socket.timeout) as e:
                last = WBError(0, url, str(e))
                if attempt < self.retries:
                    wait = min(30, 2 ** attempt)
                    self._log("network retry in", wait, "s:", e)
                    time.sleep(wait)
                    continue
                raise last
        raise last
    @staticmethod
    def _retry_after(e):
        try:
            v = e.headers.get("Retry-After")
            return float(v) if v else None
        except Exception:
            return None
    def get_new_orders(self):
        ""
        r = self.request("GET", "/api/v3/orders/new") or {}
        return r.get("orders") or []
    def get_orders(self, date_from=None, date_to=None, limit=1000, max_pages=100):
        ""
        out, nxt, pages = [], 0, 0
        while pages < max_pages:
            r = self.request("GET", "/api/v3/orders", query={
                "limit": limit, "next": nxt, "dateFrom": date_from, "dateTo": date_to,
            }) or {}
            batch = r.get("orders") or []
            out.extend(batch)
            pages += 1
            nxt = r.get("next")
            if not batch or not nxt or nxt == 0:
                break
        return out
    def get_statuses(self, order_ids):
        ""
        res = {}
        for chunk in _chunks(list(order_ids), 1000):
            r = self.request("POST", "/api/v3/orders/status",
                             body={"orders": [int(x) for x in chunk]}) or {}
            for o in r.get("orders") or []:
                res[int(o.get("id"))] = {
                    "supplierStatus": o.get("supplierStatus"),
                    "wbStatus": o.get("wbStatus"),
                }
        return res
    def get_stickers(self, order_ids, fmt="png", width=58, height=40):
        """
        POST /api/v3/orders/stickers — по 100 id, только confirm-заказы.
        -> dict order_id -> {'orderId','partA','partB','barcode','file'(bytes|None)}
        """
        assert fmt in ("svg", "zplv", "zplh", "png"), "fmt: svg|zplv|zplh|png"
        assert (width, height) in ((58, 40), (40, 30)), "допустимо 58x40 или 40x30"
        out = {}
        for chunk in _chunks(list(order_ids), 100):
            r = self.request(
                "POST", "/api/v3/orders/stickers",
                query={"type": fmt, "width": width, "height": height},
                body={"orders": [int(x) for x in chunk]},
            ) or {}
            for st in r.get("stickers") or []:
                f = st.get("file")
                blob = None
                if f:
                    try:
                        blob = base64.b64decode(f)
                    except Exception:
                        blob = f.encode("utf-8") if isinstance(f, str) else None
                oid = int(st.get("orderId"))
                why = "" if blob else "WB не прислал файл стикера"
                if blob is not None and not _sticker_looks_ok(blob, fmt):
                    why = "WB вернул не стикер: %d байт" % len(blob)
                    blob = None
                out[oid] = {
                    "orderId": oid,
                    "partA": st.get("partA"),
                    "partB": st.get("partB"),
                    "barcode": st.get("barcode"),
                    "file": blob,
                    "why": why,
                }
        return out
    def _try_ways(self, kind, ways):
        """ways: [(метод, путь, тело), ...] -> (ответ, применённый способ)."""
        errs = []
        for method, path, body in _ways_order(kind, ways):
            real = ways.index((method, path, body))
            try:
                r = self.request(method, path, body=body) or {}
            except WBError as e:
                errs.append(e)
                if _other_way_may_help(e):
                    self._log("способ не подошёл:", method, path, getattr(e, "status", ""))
                    continue
                raise
            _ways_remember(kind, real)
            return r, (method, path)
        # Отказали все адреса. Наружу отдаём самый содержательный отказ: 404 и
        # «method not allowed» значат «не туда постучались», а настоящая причина
        # (например, заказ ещё в статусе new) приходит другим ответом.
        for e in errs:
            if (getattr(e, "status", 0) or 0) not in (404, 0):
                raise e
        raise errs[-1]

    def get_meta(self, order_id):
        """GET /api/v3/orders/{id}/meta -> {'sgtin': [...], 'gtin': '...', ...}

        WB отдаёт значения обёрнутыми: {"meta": {"sgtin": {"value": [...]}}},
        поэтому наружу отдаём плоский словарь, а сырой ответ — в '_raw'.
        """
        oid = int(order_id)
        ways = [("GET", "/api/v3/orders/%s/meta" % oid, None),
                ("GET", "/api/v3/dbw/orders/%s/meta" % oid, None),
                ("GET", "/api/marketplace/v3/dbw/orders/%s/meta" % oid, None)]
        r, used = self._try_ways("meta", ways)
        raw = r.get("meta") if isinstance(r.get("meta"), dict) else {}
        flat = {}
        for k, v in raw.items():
            flat[k] = v.get("value") if isinstance(v, dict) else v
        codes = _meta_sgtins(r)
        if codes:
            flat["sgtin"] = codes
        flat.setdefault("sgtin", [])
        flat["_raw"] = raw
        flat["_way"] = used
        return flat
    def put_sgtin(self, order_id, sgtin):
        ""
        return self.put_sgtins(order_id, [sgtin])
    def put_sgtins(self, order_id, sgtins):
        """
        PUT /api/v3/orders/{id}/meta/sgtin — весь набор кодов заказа ОДНИМ запросом.

        Заказ может содержать несколько единиц товара, то есть несколько
        DataMatrix. WB перезаписывает привязку целиком, поэтому N отдельных
        запросов оставили бы на заказе только последний код.
        """
        codes = [str(c) for c in (sgtins or []) if str(c)]
        if not codes:
            raise ValueError("пустой список sgtin")
        oid = int(order_id)
        one = {"sgtins": codes}
        pack = {"orders": [{"orderId": oid, "sgtins": codes}]}
        ways = [("PUT", "/api/v3/orders/%s/meta/sgtin" % oid, one),
                ("POST", "/api/v3/orders/%s/meta/sgtin" % oid, one),
                ("POST", "/api/v3/dbw/orders/meta/sgtin", pack),
                ("POST", "/api/marketplace/v3/dbw/orders/meta/sgtin", pack)]
        r, _used = self._try_ways("sgtin", ways)
        return r
    def create_supply(self, name):
        r = self.request("POST", "/api/v3/supplies", body={"name": name}) or {}
        return r.get("id")
    def add_order_to_supply(self, supply_id, order_id):
        ""
        return self.request("PATCH",
                            "/api/v3/supplies/%s/orders/%s" % (supply_id, int(order_id)))
    def add_orders_to_supply_bulk(self, supply_id, order_ids):
        """Пакетного метода в актуальном v3 нет — идём циклом по одному заказу.

        Legacy `/api/marketplace/v3/supplies/{s}/orders` с полем `orderIds`
        в текущей документации FBS отсутствует, поэтому не используем.
        """
        added, failed, errors = 0, 0, []
        for oid in order_ids:
            try:
                self.add_order_to_supply(supply_id, oid)
                added += 1
            except WBError as e:
                failed += 1
                errors.append({"orderId": int(oid), "status": e.status,
                               "body": (e.body or "")[:200]})
        return {"added": added, "failed": failed, "errors": errors}
    def supply_order_ids(self, supply_id):
        ids = []
        for o in self.supply_orders(supply_id):
            ids.append(int(o["id"]) if isinstance(o, dict) else int(o))
        return ids
    def deliver_supply(self, supply_id):
        return self.request("PATCH", "/api/v3/supplies/%s/deliver" % supply_id)
    def supply_qr(self, supply_id, fmt="png"):
        return self.request("GET", "/api/v3/supplies/%s/barcode" % supply_id,
                            query={"type": fmt}, raw=True)
    def get_reshipment_orders(self):
        ""
        r = self.request("GET", "/api/v3/supplies/orders/reshipment") or {}
        return r.get("orders") or []
    def cancel_order(self, order_id):
        ""
        return self.request("PATCH", "/api/v3/orders/%s/cancel" % int(order_id))
    def status_history(self, order_ids):
        ""
        out = []
        for chunk in _chunks([int(x) for x in order_ids], 100):
            r = self.request("POST", "/api/v3/orders/status/history",
                             body={"orders": chunk}) or {}
            out.extend(r.get("orders") or [])
        return out
    def orders_client(self, order_ids):
        ""
        out = []
        for chunk in _chunks([int(x) for x in order_ids], 100):
            r = self.request("POST", "/api/v3/orders/client",
                             body={"orders": chunk}) or {}
            out.extend(r.get("orders") or [])
        return out
    def external_stickers(self, order_ids):
        ""
        out = []
        for chunk in _chunks([int(x) for x in order_ids], 100):
            r = self.request("POST", "/api/v3/files/orders/external-stickers",
                             body={"orders": chunk})
            if isinstance(r, list):
                out.extend(r)
            elif isinstance(r, dict):
                out.extend(r.get("stickers") or r.get("orders") or [])
        return out
    def delete_meta(self, order_id, key):
        ""
        key = str(key).strip().lower()
        if key not in ("uin", "imei", "gtin", "sgtin"):
            raise ValueError("key должен быть одним из: uin, imei, gtin, sgtin")
        return self.request("DELETE", "/api/v3/orders/%s/meta" % int(order_id),
                            query={"key": key})
    def put_uin(self, order_id, uin):
        uin = str(uin).strip()
        if len(uin) != 16 or not uin.isdigit():
            raise ValueError("UIN — ровно 16 цифр")
        return self.request("PUT", "/api/v3/orders/%s/meta/uin" % int(order_id),
                            body={"uin": uin})
    def put_imei(self, order_id, imei):
        imei = str(imei).strip()
        if len(imei) != 15 or not imei.isdigit():
            raise ValueError("IMEI — ровно 15 цифр (только IMEI/IMEI1, без IMEI2)")
        return self.request("PUT", "/api/v3/orders/%s/meta/imei" % int(order_id),
                            body={"imei": imei})
    def put_gtin(self, order_id, gtin):
        gtin = str(gtin).strip()
        if len(gtin) != 13 or not gtin.isdigit():
            raise ValueError("GTIN — ровно 13 цифр")
        return self.request("PUT", "/api/v3/orders/%s/meta/gtin" % int(order_id),
                            body={"gtin": gtin})
    def put_expiration(self, order_id, expiration):
        ""
        return self.request("PUT", "/api/v3/orders/%s/meta/expiration" % int(order_id),
                            body={"expiration": str(expiration).strip()})
    def list_supplies(self, limit=1000, max_pages=50):
        ""
        out, nxt, page = [], 0, 0
        while page < max_pages:
            r = self.request("GET", "/api/v3/supplies",
                             query={"limit": min(1000, int(limit)), "next": nxt}) or {}
            batch = r.get("supplies") or []
            out.extend(batch)
            nxt = r.get("next")
            page += 1
            if not batch or not nxt or nxt == 0:
                break
        return out
    def get_supply(self, supply_id):
        return self.request("GET", "/api/v3/supplies/%s" % supply_id) or {}
    def delete_supply(self, supply_id):
        ""
        return self.request("DELETE", "/api/v3/supplies/%s" % supply_id)
    def supply_orders(self, supply_id):
        ""
        r = self.request("GET", "/api/v3/supplies/%s/orders" % supply_id)
        if isinstance(r, list):
            return r
        r = r or {}
        return r.get("orders") or r.get("orderIds") or []
    def trbx_list(self, supply_id):
        r = self.request("GET", "/api/v3/supplies/%s/trbx" % supply_id) or {}
        return r.get("trbxes") or []
    def add_trbx(self, supply_id, amount):
        amount = int(amount)
        if not 1 <= amount <= 1000:
            raise ValueError("коробок за раз: от 1 до 1000")
        r = self.request("POST", "/api/v3/supplies/%s/trbx" % supply_id,
                         body={"amount": amount}) or {}
        return r.get("trbxes") or r
    def delete_trbx(self, supply_id, trbx_ids):
        return self.request("DELETE", "/api/v3/supplies/%s/trbx" % supply_id,
                            body={"trbxIds": [str(x) for x in trbx_ids]})
    def trbx_stickers(self, supply_id, trbx_ids):
        r = self.request("POST", "/api/v3/supplies/%s/trbx/stickers" % supply_id,
                         body={"trbxIds": [str(x) for x in trbx_ids]}) or {}
        return r.get("stickers") or r
    def pass_offices(self):
        ""
        r = self.request("GET", "/api/v3/passes/offices")
        return r if isinstance(r, list) else (r or {}).get("offices") or []
    def list_passes(self):
        r = self.request("GET", "/api/v3/passes")
        return r if isinstance(r, list) else (r or {}).get("passes") or []
    def create_pass(self, first_name, last_name, car_model, car_number, office_id):
        ""
        first_name = str(first_name).strip()
        last_name = str(last_name).strip()
        car_model = str(car_model).strip()
        car_number = str(car_number).strip().upper()
        if not (6 <= len(first_name) + len(last_name) <= 100):
            raise ValueError("ФИО целиком: от 6 до 100 символов")
        if not 1 <= len(car_model) <= 100:
            raise ValueError("модель авто: от 1 до 100 символов")
        if not 6 <= len(car_number) <= 9 or not car_number.isalnum():
            raise ValueError("номер авто: 6-9 символов, только буквы и цифры")
        r = self.request("POST", "/api/v3/passes", body={
            "firstName": first_name, "lastName": last_name,
            "carModel": car_model, "carNumber": car_number,
            "officeId": int(office_id),
        }) or {}
        return r.get("id")
    def update_pass(self, pass_id, first_name=None, last_name=None,
                    car_model=None, car_number=None, office_id=None):
        body = {}
        if first_name is not None:
            body["firstName"] = str(first_name).strip()
        if last_name is not None:
            body["lastName"] = str(last_name).strip()
        if car_model is not None:
            body["carModel"] = str(car_model).strip()
        if car_number is not None:
            body["carNumber"] = str(car_number).strip().upper()
        if office_id is not None:
            body["officeId"] = int(office_id)
        if not body:
            raise ValueError("нечего обновлять")
        return self.request("PUT", "/api/v3/passes/%s" % int(pass_id), body=body)
    def delete_pass(self, pass_id):
        return self.request("DELETE", "/api/v3/passes/%s" % int(pass_id))
def token_problem(tok):
    """
    Почему этот токен нельзя отправить в HTTP-заголовке Authorization.

    Токен WB — длинная строка из латиницы/цифр/символов. HTTP-заголовки
    кодируются в latin-1, поэтому кириллица в токене не уходит вообще:
    urllib падает с «'latin-1' codec can't encode characters» ещё до запроса,
    и человек видит это как «sgtin: ошибок 3» без внятной причины.
    Ловим заранее и говорим прямо, что не так.
    """
    if not tok:
        return "токен пустой"
    bad = [(i, ch) for i, ch in enumerate(tok) if ord(ch) > 126 or ord(ch) < 33]
    if bad:
        i, ch = bad[0]
        return ("в токене символ %r (позиция %d) — заголовок Authorization "
                "допускает только латиницу и цифры без пробелов" % (ch, i + 1))
    return ""
_TOKEN_NAMES = (
    os.path.join("токен", "токен вб.txt"),
    os.path.join("токен", "токен вб.txt.txt"),      # Блокнот дописал .txt к имени
    "токен вб.txt",
    "токен вб.txt.txt",
    os.path.join("токен", "token.txt"),
    os.path.join("токен", "token"),
    "token.txt",
    "token",
)


def _read_bytes(path):
    try:
        with io.open(path, "rb") as f:
            return f.read()
    except OSError:
        return b""


def token_text(raw):
    """
    Токен так, как его сохранил Блокнот: UTF-8, «Юникод» (UTF-16 с BOM) или ANSI (cp1251).

    Пункт «Юникод» в списке кодировок Блокнота даёт UTF-16: между байтами лежат нули.
    Прочитанный как UTF-8 такой файл выглядит «нормально», но с \x00 внутри — токен
    отправляется в WB, WB отвечает отказом, а человек уверен, что файл правильный.
    BOM разбираем сами, а не надеемся на одну кодировку.
    """
    if not raw:
        return ""
    if raw[:2] in (b"\xff\xfe", b"\xfe\xff"):
        encs = ["utf-16"]
    elif raw[:3] == b"\xef\xbb\xbf":
        encs = ["utf-8-sig"]
    elif b"\x00" in raw[:400]:
        encs = ["utf-16-le", "utf-16-be"]
    else:
        encs = ["utf-8", "cp1251", "cp866"]
    for enc in encs:
        try:
            t = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        t = t.replace("\ufeff", "").strip()
        if t and "\x00" not in t:
            return t
    return raw.decode("utf-8", "replace").replace("\x00", "").strip()


def token_places(script_dir=".", extra_dirs=None):
    """Все места, где программа ищет токен — чтобы можно было показать их человеку."""
    places, seen = [], set()
    for d in [script_dir] + list(extra_dirs or []):
        if not d:
            continue
        key = os.path.abspath(d)
        if key in seen:
            continue
        seen.add(key)
        for n in _TOKEN_NAMES:
            places.append(os.path.join(d, n))
    return places


def load_token(explicit=None, script_dir=".", extra_dirs=None):
    """
    Ищет токен в таком порядке:
      1) аргумент/переменная WB_TOKEN
      2) <скрипт>/токен/токен вб.txt      <- путь из твоего диалога
      3) <скрипт>/токен вб.txt, token.txt, token
      4) то же самое в extra_dirs (корень комплекта — там, где батник)
      5) единственный файл в папке «токен» под другим именем
    Возвращает (token, путь).
    """
    if explicit:
        return explicit.strip(), "<аргумент>"
    env = os.environ.get("WB_TOKEN")
    if env:
        return env.strip(), "$WB_TOKEN"
    dirs, seen = [], set()
    for d in [script_dir] + list(extra_dirs or []):
        if not d or not os.path.isdir(d):
            continue
        key = os.path.abspath(d)
        if key in seen:
            continue
        seen.add(key)
        dirs.append(d)
    for d in dirs:
        for n in _TOKEN_NAMES:
            p = os.path.join(d, n)
            if not os.path.isfile(p):
                continue
            t = token_text(_read_bytes(p))
            if t:
                return t, p
    for d in dirs:
        folder = os.path.join(d, "токен")
        try:
            inside = [n for n in sorted(os.listdir(folder))
                      if not n.startswith(".") and os.path.isfile(os.path.join(folder, n))]
        except OSError:
            continue
        for n in inside:
            t = token_text(_read_bytes(os.path.join(folder, n)))
            # Файл с другим именем берём только если это похоже на токен: иначе случайная
            # записка «привет» уедет в WB как токен и даст отказ вместо «нет токена».
            if t and not token_problem(t) and len(t) >= 30 and " " not in t:
                return t, os.path.join(folder, n)
    return None, None
