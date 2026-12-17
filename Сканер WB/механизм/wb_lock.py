"""
wb_lock.py — один работающий экземпляр программы на папку с данными.

Зачем
-----
Два окна (или .bat, нажатый дважды) пишут в один `data/pairs.json`. Атомарная
запись спасает файл от «полузаписи», но не спасает от гонки: процесс A прочитал
хранилище, процесс B добавил пару и записал, процесс A записал свой снимок — и
пара из B исчезла. Поэтому второй экземпляр просто не запускается.

Как
---
Файл-замок `data/wb_scanner.lock`, который держит сама ОС: на Windows —
`msvcrt.locking`, на Linux/macOS — `fcntl.flock`. Такой замок снимается
автоматически, когда процесс завершился любым способом (в том числе при
выключении питания), поэтому «вечных» замков и «удалите lock-файл» не бывает.
Внутри файла — PID и время запуска, чтобы сообщение было человеческим.

Только стандартная библиотека. Без побочных эффектов при импорте.
"""
import io
import os
import time
__all__ = ["AlreadyRunning", "Lock", "acquire", "read_info"]
class AlreadyRunning(Exception):
    ""
    def __init__(self, path, info=""):
        self.path = path
        self.info = info or ""
        msg = "программа уже запущена (замок %s%s)" % (path, ": " + info if info else "")
        Exception.__init__(self, msg)
def read_info(path):
    ""
    try:
        with io.open(path, "r", encoding="utf-8", errors="replace") as f:
            return f.read().strip().replace("\r", " ")
    except OSError:
        return ""
def _busy(errno_value):
    ""
    busy = [13, 11]
    for name in ("EDEADLK", "EDEADLOCK", "EWOULDBLOCK", "EACCES", "EAGAIN"):
        code = getattr(__import__("errno"), name, None)
        if code is not None:
            busy.append(code)
    return errno_value in busy
class Lock(object):
    """
    Захваченный замок. `release()` можно вызывать сколько угодно раз.

    `Lock.soft = True` означает, что ОС замки не дала (сеть, FAT, экзотика):
    программа работает без защиты, но об этом сказано в stderr вызывающим кодом.
    """
    def __init__(self, path):
        self.path = path
        self.fh = None
        self.soft = False
        self._unlock = None
    def _open(self):
        self.fh = io.open(self.path, "a+b")
    def _take(self):
        fh = self.fh
        if os.name == "nt":
            import msvcrt
            fh.seek(0)
            if fh.read(1) == b"":
                fh.seek(0)
                fh.write(b"\0")
                fh.flush()
            fh.seek(0)
            msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            def unlock():
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
        else:
            import fcntl
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            def unlock():
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        self._unlock = unlock
    def _stamp(self):
        ""
        try:
            self.fh.seek(0)
            self.fh.truncate()
            self.fh.write(("pid=%s, запуск %s\n" % (os.getpid(),
                                                    time.strftime("%Y-%m-%d %H:%M:%S"))).encode("utf-8"))
            self.fh.flush()
        except OSError:
            pass
    def release(self):
        if self.fh is None:
            return
        if self._unlock is not None:
            try:
                self._unlock()
            except OSError:
                pass
            self._unlock = None
        try:
            self.fh.close()
        except OSError:
            pass
        self.fh = None
    def __enter__(self):
        return self
    def __exit__(self, *exc):
        self.release()
        return False
    def __del__(self):
        try:
            self.release()
        except Exception:
            pass
def acquire(path, wait=1.0, poll=0.1):
    """
    Взять единственный замок на `path`.

    wait — сколько секунд ждать, если занято (двойной клик по .bat, пока прошлый
    экземпляр ещё закрывается). wait=0 — не ждать вовсе.
    -> Lock | raise AlreadyRunning
    """
    deadline = time.time() + max(0.0, float(wait or 0))
    while True:
        lock = Lock(path)
        try:
            lock._open()
        except OSError as e:
            lock.soft = True
            lock.info_err = str(e)
            return lock
        try:
            lock._take()
        except OSError as e:
            lock.release()
            if not _busy(getattr(e, "errno", None)):
                soft = Lock(path)
                soft.soft = True
                soft.info_err = str(e)
                return soft
            if time.time() >= deadline:
                raise AlreadyRunning(path, read_info(path))
            time.sleep(poll)
            continue
        lock._stamp()
        return lock
