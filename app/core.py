"""Конфигурация, настройки, база заданий, авторизация и фоновые обработчики."""
import contextlib
import copy
import ctypes
import datetime as dt
import hashlib
import hmac
import json
import logging
import math
import os
import secrets
import shutil
import signal
import sqlite3
import subprocess
import sys
import threading
import time
import traceback
import uuid

from .pipeline.common import dur
from .settings_schema import DEFAULTS, SCHEMA

APP_DIR = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(APP_DIR)


def _read_first_line(path):
    try:
        with open(path, encoding="utf-8") as fh:
            return (fh.readline() or "").strip()
    except OSError:
        return ""


VERSION = _read_first_line(os.path.join(ROOT, "VERSION")) or "dev"
BUILD_FILE = os.path.join(APP_DIR, "BUILD")      # «коммит дата»: пишут make_bundle.sh, install.sh, update.sh, Docker


def _build():
    """Сборка — коммит и его дата: одна версия (VERSION) у разных сборок отличается. Из файла app/BUILD (есть в
    дистрибутиве и после установки или обновления), иначе — из git рабочей копии (запуск из исходников)."""
    b = os.environ.get("KORREKTOR_BUILD") or _read_first_line(BUILD_FILE)
    if not b and os.path.isdir(os.path.join(ROOT, ".git")):
        try:
            git = ["git", "-c", f"safe.directory={ROOT}", "-C", ROOT]
            r = subprocess.run(git + ["log", "-1", "--format=%h %cs"], capture_output=True, text=True, timeout=5, check=False)
            b = r.stdout.strip() if r.returncode == 0 else ""
            if b:
                d = subprocess.run(git + ["status", "--porcelain", "--untracked-files=no", "--", ".", ":!dist"], capture_output=True,
                                   text=True, timeout=5, check=False)
                if d.returncode == 0 and d.stdout.strip():         # незафиксированные изменения — «+» у коммита
                    c, _, day = b.partition(" ")
                    b = f"{c}+ {day}"
        except (OSError, subprocess.SubprocessError):
            b = ""
    return b[:60]


BUILD = _build()
if BUILD:
    os.environ["KORREKTOR_BUILD"] = BUILD         # процессы заданий наследуют, git не вызывается повторно


def build_label(build=None):
    """«сборка a382dd4 от 11.10.2026» или пустая строка."""
    build = BUILD if build is None else build
    if not build:
        return ""
    commit, _, day = build.partition(" ")
    try:
        day = dt.date.fromisoformat(day.strip()).strftime("%d.%m.%Y")
    except ValueError:
        day = day.strip()
    return f"сборка {commit}" + (f" от {day}" if day else "")


VERSION_FULL = VERSION + (f" ({build_label()})" if BUILD else "")
DATA = os.path.abspath(os.environ.get("KORREKTOR_DATA") or os.path.join(ROOT, "data"))
JOBS = os.path.join(DATA, "jobs")
BATCHES = os.path.join(DATA, "batches")
SETTINGS_FILE = os.path.join(DATA, "settings.json")
CUSTOM_PROMPT = os.path.join(DATA, "custom_prompt.md")      # свой мастер-промпт: в папке данных (переживает обновления и Docker)
DB_FILE = os.path.join(DATA, "korrektor.db")
for d in (DATA, JOBS, BATCHES):
    os.makedirs(d, exist_ok=True)

log = logging.getLogger("korrektor")
logging.getLogger("httpx").setLevel(logging.WARNING)          # иначе в журнал попадает адрес с токеном бота Telegram
logging.basicConfig(level=os.environ.get("KORREKTOR_LOG", "INFO"),
                    format="%(asctime)s %(levelname)s %(message)s")

def _secret():
    """Ключ подписи сеансов: из KORREKTOR_SECRET или случайный, созданный один раз в папке данных."""
    s = os.environ.get("KORREKTOR_SECRET")
    if s:
        return s
    p = os.path.join(DATA, ".secret")
    if not os.path.exists(p):
        try:
            fd = os.open(p, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w", encoding="ascii") as fh:
                fh.write(secrets.token_hex(32))
        except FileExistsError:
            pass
    with open(p, encoding="utf-8") as fh:
        value = fh.read().strip()
    if not value:
        raise RuntimeError("Пустой ключ подписи сеансов в .secret")
    return value


SECRET = _secret()
ADMIN_PASSWORD = os.environ.get("KORREKTOR_ADMIN_PASSWORD", "")


# ------------------------------------------------------------------ настройки
_lock = threading.RLock()            # повторный вход: load_settings может сохранить миграцию


SETTINGS_VERSION = 13


def _migrate(st):
    """Новые значения по умолчанию для сохраненных настроек прежних версий (выполняется один раз)."""
    v = int(st.get("_version") or 0)
    if v < 13:
        fm = list(st.get("report_formats") or [])
        if "docx_review" not in fm:                     # 1.3: правки в исходном Word
            st["report_formats"] = fm + ["docx_review"]
    st["_version"] = SETTINGS_VERSION
    return st


_settings_cache = {"key": None, "value": None}
_SCALARS = (str, int, float, bool, type(None))
_settings_cache_lock = threading.Lock()        # отдельная от _lock: чтение настроек не ждет очередь заданий


def _settings_key():
    try:
        s = os.stat(SETTINGS_FILE)
        return s.st_mtime_ns, s.st_size, s.st_ino     # os.replace дает новый inode — любая запись меняет ключ
    except OSError:
        return None


def load_settings():
    """Настройки (копия; изменять ее можно). Файл читается заново только после его изменения: функция
    вызывается по нескольку раз на каждый запрос, в том числе в потоке обработки событий веб-сервера."""
    key = _settings_key()
    if key is not None:
        with _settings_cache_lock:
            cached = _settings_cache["value"] if _settings_cache["key"] == key else None
        if cached is not None:
            return {k: v if isinstance(v, _SCALARS) else copy.deepcopy(v) for k, v in cached.items()}
    st = _load_settings_file(key)
    if key is not None and _settings_key() == key:        # файл не меняли во время чтения
        with _settings_cache_lock:
            _settings_cache.update(key=key, value=copy.deepcopy(st))
    return st


def _settings_written():
    with _settings_cache_lock:
        _settings_cache.update(key=None, value=None)


def _load_settings_file(key):
    st = copy.deepcopy(DEFAULTS)
    saved = {}
    if os.path.exists(SETTINGS_FILE):
        try:
            with open(SETTINGS_FILE, encoding="utf-8") as fh:
                saved = json.load(fh)
            if not isinstance(saved, dict):
                raise TypeError("ожидается JSON-объект")
        except Exception:
            log.exception("settings.json поврежден, используются значения по умолчанию")
            saved = {}
    for k, v in saved.items():                        # значения проверяются по схеме: испорченный файл не роняет проверки
        if k in SCHEMA:
            try:
                st[k] = coerce(k, v)
            except Exception:  # noqa
                st[k] = copy.deepcopy(DEFAULTS[k])
        else:
            st[k] = v
    try:
        version = int(saved.get("_version") or 0)
    except (ValueError, TypeError, OverflowError):
        log.warning("некорректная версия settings.json — автоматическая миграция пропущена")
        st.pop("_version", None)
        return st
    if saved and version < SETTINGS_VERSION:
        _migrate(st)
        try:
            # Пока читали и обновляли старый формат, администратор мог уже сохранить новые настройки.
            with _lock:
                if key is not None and _settings_key() == key:
                    save_settings(st)
        except OSError:
            pass
    return st


def _write_settings(clean):
    """Запись settings.json через временный файл. Ошибка записи (диск переполнен) не оставляет обрезанный файл:
    она всплывает до замены, а не теряется при закрытии файла."""
    tmp = f"{SETTINGS_FILE}.{os.getpid()}.tmp"
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(clean, fh, ensure_ascii=False, indent=1)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o600)
        os.replace(tmp, SETTINGS_FILE)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    finally:
        _settings_written()


def update_settings(fn):
    """Чтение → изменение → запись настроек под блокировкой (параллельные изменения не теряются)."""
    with _lock:
        st = load_settings()
        fn(st)
        clean = {k: v for k, v in st.items() if k in SCHEMA}
        clean["_version"] = SETTINGS_VERSION
        _write_settings(clean)
        return st


def save_settings(values):
    with _lock:
        clean = {k: v for k, v in values.items() if k in SCHEMA or k == "_version"}
        clean["_version"] = SETTINGS_VERSION
        _write_settings(clean)


def coerce(key, raw):
    s = SCHEMA[key]
    t = s["type"]
    if t == "bool":
        return raw in (True, "on", "1", "true", "yes")
    if t == "int":
        try:
            v = int(float(str(raw).replace(",", ".")))
        except (ValueError, OverflowError):
            return s["default"]
        return max(s.get("min", v), min(s.get("max", v), v))
    if t == "float":
        try:
            v = float(str(raw).replace(",", "."))
            if not math.isfinite(v):
                raise ValueError
        except ValueError:
            return s["default"]
        return max(s.get("min", v), min(s.get("max", v), v))
    if t == "multi":
        vals = list(raw) if isinstance(raw, (list, tuple)) else [raw] if raw else []
        allowed = {o[0] for o in s.get("options") or []}
        return [v for v in vals if isinstance(v, str) and (not allowed or v in allowed)]
    if t == "select":
        allowed = [o[0] for o in s["options"]]
        return raw if raw in allowed else s["default"]
    return str(raw if raw is not None else "")


# ------------------------------------------------------------------ база
class _Conn(sqlite3.Connection):
    """Соединение для «with db() as c:» — при выходе из блока фиксация (или откат) и закрытие. Прежде соединения
    не закрывались: с Python 3.11 они держатся циклическими ссылками до сборки мусора, и открытые файлы базы
    копились под нагрузкой."""

    def __exit__(self, et, ev, tb):
        try:
            return super().__exit__(et, ev, tb)
        finally:
            self.close()


_wal = {"on": None}


def db():
    con = sqlite3.connect(DB_FILE, timeout=30, factory=_Conn)
    con.row_factory = sqlite3.Row
    try:
        if _wal["on"] is None:
            _wal["on"] = con.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
        if _wal["on"]:
            con.execute("PRAGMA synchronous=NORMAL")   # в режиме WAL надежно и без fsync на каждую запись
    except sqlite3.Error:
        pass
    return con


def _enable_wal():
    """Режим WAL: чтение не ждет записи. Без него каждая запись (ход задания раз в секунду, журнал действий)
    блокирует всех читателей, а проверка входа на каждом запросе ждала до 30 секунд в потоке событий веб-сервера —
    сервис «зависал» целиком, включая /api/health."""
    try:
        con = sqlite3.connect(DB_FILE, timeout=30)
        try:
            mode = con.execute("PRAGMA journal_mode=WAL").fetchone()[0].lower()
        finally:
            con.close()
        _wal["on"] = mode == "wal"
        if mode != "wal":
            log.warning("база данных: режим WAL недоступен (%s) — папка данных на сетевом диске?", mode)
    except sqlite3.Error:
        log.exception("база данных: режим WAL не включен")


_service_lock = None
INTERRUPTED_UPLOAD = "загрузка прервана перезапуском службы"


def _claim_service():
    """Один владелец очереди и планировщиков на папку данных. До любых миграций или восстановления очереди."""
    import fcntl
    global _service_lock
    path = os.path.join(DATA, ".service.lock")
    with _lock:
        if _service_lock and _service_lock[0:2] == (os.getpid(), path):
            return
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            os.close(fd)
            if not isinstance(exc, BlockingIOError):
                raise
            raise RuntimeError("Папка данных уже занята другим процессом Корректора. "
                               "Запускайте один процесс веб-сервера, число обработчиков меняйте в настройках.") from exc
        if _service_lock:
            os.close(_service_lock[2])
        _service_lock = (os.getpid(), path, fd)


def _import_prompt(c, legacy_prompt):
    # После переноса администратор может явно выбрать встроенный промпт.
    # Отсутствие файла в данных тогда не означает, что миграцию надо повторить.
    if c.execute("SELECT 1 FROM app_meta WHERE key='prompt_migrated'").fetchone():
        return
    old = legacy_prompt if legacy_prompt is not None else os.path.join(APP_DIR, "prompts", "custom_prompt.md")
    if legacy_prompt is None and not os.path.isfile(old):
        return
    if os.path.isfile(old) and not os.path.exists(CUSTOM_PROMPT):
        try:
            shutil.copy(old, CUSTOM_PROMPT)
        except OSError:
            if legacy_prompt is not None:
                raise
            log.warning("не удалось перенести custom_prompt.md в папку данных")
            return
    c.execute("INSERT OR IGNORE INTO app_meta VALUES('prompt_migrated',1)")


def init_db(*, legacy_prompt=None):
    from . import users
    _claim_service()
    _enable_wal()
    users.init()
    with db() as c:
        c.execute("CREATE TABLE IF NOT EXISTS app_meta(key TEXT PRIMARY KEY, value INTEGER NOT NULL)")
        _import_prompt(c, legacy_prompt)
        c.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id INTEGER PRIMARY KEY AUTOINCREMENT, batch TEXT, name TEXT, filename TEXT, created TEXT,
            status TEXT, progress REAL DEFAULT 0, step TEXT DEFAULT '', pages INTEGER DEFAULT 0,
            findings INTEGER DEFAULT 0, verify_ok INTEGER DEFAULT 0, verify_score TEXT DEFAULT '',
            error TEXT DEFAULT '', size INTEGER DEFAULT 0, settings TEXT DEFAULT '{}', finished TEXT)""")
        cols = {r[1] for r in c.execute("PRAGMA table_info(jobs)")}
        for col, ddl in (("started", "TEXT"), ("owner", "TEXT DEFAULT ''"), ("author", "TEXT DEFAULT ''"),
                         ("department", "TEXT DEFAULT ''"), ("doc_type", "TEXT DEFAULT ''"),   # миграции 1.0–1.2
                         ("beat", "REAL DEFAULT 0"),           # 1.6: время последних признаков работы задания
                         ("attempts", "INTEGER DEFAULT 0"),    # сколько раз подряд задание бралось в работу
                         ("attempt_id", "INTEGER DEFAULT 0"),  # монотонный номер запуска, не обнуляется при повторе
                         ("source_name", "TEXT DEFAULT ''"), ("source_sha256", "TEXT DEFAULT ''"),
                         ("generation", "INTEGER DEFAULT 0"), ("restore_base", "INTEGER NOT NULL DEFAULT 0"),
                         ("revision", "INTEGER DEFAULT 0"),
                         ("report_revision", "INTEGER DEFAULT 0")):
            if col not in cols:
                c.execute(f"ALTER TABLE jobs ADD COLUMN {col} {ddl}")
        c.execute("CREATE INDEX IF NOT EXISTS jobs_batch ON jobs(batch)")
        c.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status)")
        # До появления версий решения сохранялись без пересборки. При первом скачивании
        # нужен новый отчет, даже если предыдущая миграция уже добавила два нулевых счетчика.
        # Оригиналы старых заданий также не имели контрольной суммы. Повторный запуск
        # init_db не меняет уже обновленные версии, файлы согласованных заданий не трогаем.
        c.execute("UPDATE jobs SET revision=1 WHERE status='done' AND generation=0 AND revision=0 "
                  "AND report_revision=0 AND COALESCE(source_sha256,'')=''")
        # задание, на котором служба уже несколько раз аварийно завершалась, снова в очередь не ставится:
        # иначе оно первым уходит в работу после каждого перезапуска и роняет службу по кругу
        c.execute("UPDATE jobs SET status='failed', step='Ошибка', progress=0, error=? "
                  "WHERE status='running' AND attempts>=?",
                  ((f"обработка {MAX_ATTEMPTS} раза подряд прерывалась остановкой или аварийным завершением службы — "
                   "задание снято с очереди. Проверьте журнал службы; перезапустить проверку можно кнопкой "
                   "«Проверить заново»"),
                   MAX_ATTEMPTS))
        c.execute("UPDATE jobs SET status='queued', progress=0, step='В очереди' WHERE status='running'")
        c.execute("UPDATE jobs SET status='failed', error=?, step='Ошибка' WHERE status='uploading'",
                  (INTERRUPTED_UPLOAD,))
        interrupted = c.execute("SELECT id,status FROM jobs WHERE status IN ('restarting','deleting')").fetchall()
    from . import workflow
    workflow.init()
    for row in interrupted:
        if row["status"] == "deleting":
            delete_job(row["id"])
        else:
            with state_lock(row["id"]):
                _reset_job(row["id"], None)


def job_dir(jid):
    return os.path.join(JOBS, str(jid))


def edit_generation(job):
    """Публичная версия меняется при восстановлении. В отпечатке согласования остается исходный номер."""
    return job.get("restore_base", 0) + job.get("generation", 0)


def get_job(jid):
    with db() as c:
        r = c.execute("SELECT * FROM jobs WHERE id=?", (jid,)).fetchone()
    return dict(r) if r else None


def list_jobs(limit=500, batch=None, owner=None):
    """owner — ограничение видимости: логин (только его задания) или users.Scope (свои + своего отдела)."""
    where, args = [], []
    scope = owner if owner is not None and not isinstance(owner, str) else None
    if batch:
        where.append("batch=?")
        args.append(batch)
    if isinstance(owner, str):
        where.append("owner=?")
        args.append(owner)
    sql = "SELECT * FROM jobs" + (" WHERE " + " AND ".join(where) if where else "")
    with db() as c:
        if batch:
            rows = c.execute(sql + " ORDER BY id", args).fetchall()
        elif scope is not None:
            rows = c.execute(sql + " ORDER BY id DESC", args).fetchall()
        else:
            rows = c.execute(sql + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
    rows = [dict(r) for r in rows]
    if scope is not None:
        rows = [r for r in rows if scope.ok(r.get("owner"), r.get("department"))]
        if not batch:
            rows = rows[:limit]
    return rows


def update_job(jid, *, expected_attempt=None, **kw):
    if not kw:
        return
    keys = ", ".join(f"{k}=?" for k in kw)
    where = "id=?"
    args = [*kw.values(), jid]
    if expected_attempt is not None:
        where += " AND attempt_id=?"
        args.append(expected_attempt)
    with db() as c:
        return c.execute(f"UPDATE jobs SET {keys} WHERE {where}", args).rowcount == 1


def create_job(batch, name, filename, size, settings, owner="", author="", department="", doc_type="",
               source_name="", source_sha256=""):
    with db() as c:
        cur = c.execute("INSERT INTO jobs(batch,name,filename,created,status,size,settings,owner,author,department,"
                        "doc_type,source_name,source_sha256) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (batch, name, filename, dt.datetime.now().isoformat(timespec="seconds"), "uploading", size,
                         json.dumps(settings, ensure_ascii=False), owner, author, department, doc_type, source_name,
                         source_sha256))
        return cur.lastrowid


def claim_idle(jid, status):
    """Атомарно переводит задание, которое сейчас не обрабатывается, в служебное состояние (удаление, перезапуск):
    обработчик не успеет взять его в работу между проверкой и действием. → True, если удалось."""
    with state_lock(jid), _lock, db() as c:
        return c.execute("UPDATE jobs SET status=?,attempt_id=attempt_id+1 "
                         "WHERE id=? AND status IN ('done', 'failed', 'queued')", (status, jid)).rowcount == 1


def delete_job(jid):
    from . import batch
    with state_lock(jid):
        job = get_job(jid)
        if not job:
            return
        if job.get("batch"):
            batch.invalidate(job["batch"])
        try:
            shutil.rmtree(job_dir(jid))
        except FileNotFoundError:
            pass
        with db() as c:
            c.execute("DELETE FROM jobs WHERE id=?", (jid,))
            c.execute("DELETE FROM job_events WHERE job=?", (jid,))


def restart_job(jid, request=None):
    """Фиксируем намерение до очистки, чтобы init_db мог завершить перезапуск после сбоя."""
    with state_lock(jid):
        if not claim_idle(jid, "restarting"):
            return False
        _reset_job(jid, request)
    kick()
    return True


def _reset_job(jid, request):
    from . import batch, workflow
    from .pipeline import office
    job = get_job(jid)
    if not job or job["status"] != "restarting":
        return
    if job.get("batch"):
        batch.invalidate(job["batch"])
    workflow.reset(request, jid, "документ проверен заново")
    error = ""
    try:
        d = job_dir(jid)
        keep = {STATE_LOCK, os.path.basename(office.checked_source(d, job))}
        for entry in os.scandir(d):
            if entry.name not in keep:
                if entry.is_dir(follow_symlinks=False):
                    shutil.rmtree(entry.path)
                else:
                    os.remove(entry.path)
    except (OSError, RuntimeError) as e:
        error = "ошибка при подготовке новой проверки: " + explain_error(e)
    with _lock:
        CANCEL.discard(jid)
        with db() as c:
            c.execute("UPDATE jobs SET status=?, progress=0, step=?, error=?, attempts=0, beat=0, "
                      "started=NULL, finished=NULL, pages=0, findings=0, verify_ok=0, verify_score='', "
                      "generation=generation+1, revision=0, report_revision=0 WHERE id=? AND status='restarting'",
                      ("failed" if error else "queued", "Ошибка" if error else "В очереди", error, jid))


class _StateLock:
    """Блокировка «прочитать → изменить → записать» state.json одного задания: между потоками (RLock) и между
    процессами (flock на файле в папке задания) — сводку пакета теперь пишет отдельный процесс."""

    def __init__(self, jid):
        self.jid, self.rlock, self.depth, self.fh = int(jid), threading.RLock(), 0, None

    def __enter__(self):
        self.rlock.acquire()
        if self.depth == 0:
            try:
                import fcntl
                self.fh = open(os.path.join(job_dir(self.jid), STATE_LOCK), "a")
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX)
            except (OSError, ImportError):
                if self.fh:
                    self.fh.close()
                self.fh = None
        self.depth += 1
        return self

    def __exit__(self, *exc):
        self.depth -= 1
        if self.depth == 0 and self.fh is not None:
            try:
                self.fh.close()                          # закрытие снимает flock
            except OSError:
                pass
            self.fh = None
        self.rlock.release()
        return False


STATE_LOCK = ".state.lock"
_state_locks = {}
_state_locks_guard = threading.Lock()


def state_lock(jid):
    """Блокировка «прочитать → изменить → записать» state.json одного задания."""
    with _state_locks_guard:
        lk = _state_locks.get(int(jid))
        if lk is None:
            lk = _state_locks[int(jid)] = _StateLock(jid)
        return lk


@contextlib.contextmanager
def bulk_state_lock(jids):
    """Не даем изменить уже сверенные версии до конца массовой записи."""
    import fcntl
    if len(jids) == 1:
        with state_lock(next(iter(jids))):
            yield
        return
    # Веб-процесс один. Его потоки захватывают RLock в одном порядке, а общая
    # блокировка с app.worker исключает запись сводки из дочернего процесса.
    # Не открываем до 5000 файлов .state.lock одновременно.
    with contextlib.ExitStack() as locks:
        for jid in sorted(jids):
            locks.enter_context(state_lock(jid).rlock)
        with open(os.path.join(BATCHES, ".summary.lock"), "a+") as summary:
            fcntl.flock(summary, fcntl.LOCK_SH)
            yield


def load_state(jid):
    p = os.path.join(job_dir(jid), "state.json")
    if not os.path.exists(p):
        return None
    try:
        with open(p, encoding="utf-8") as fh:
            return json.load(fh)
    except (OSError, ValueError):
        log.exception("state.json задания %s не читается", jid)
        return None


_umask_lock = threading.Lock()
_umask_state = {"n": 0, "old": None}


class private_umask:
    """Файлы только для владельца (umask 077) на время блока. umask — общий для всего процесса: прежде два потока
    (резервная копия и ключ второго фактора) могли «перепутать» восстановление, и процесс навсегда оставался с 077.
    Здесь счетчик: исходное значение возвращает последний вышедший из блока."""

    def __enter__(self):
        with _umask_lock:
            if _umask_state["n"] == 0:
                _umask_state["old"] = os.umask(0o077)
            _umask_state["n"] += 1
        return self

    def __exit__(self, *exc):
        with _umask_lock:
            _umask_state["n"] -= 1
            if _umask_state["n"] == 0:
                os.umask(_umask_state["old"])
        return False


def write_json_atomic(path, data, **kw):
    tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"     # номера потоков разных процессов совпадают
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, ensure_ascii=False, **kw)
    os.replace(tmp, path)


def save_state(jid, state):
    write_json_atomic(os.path.join(job_dir(jid), "state.json"), state, indent=1)


# ------------------------------------------------------------------ авторизация
def make_token(user="admin", ttl=86400 * 14, stamp=""):
    """Подписанный сеанс: логин | срок | отпечаток учетной записи (меняется при смене пароля) | подпись."""
    exp = str(int(time.time()) + ttl)
    sig = hmac.new(SECRET.encode(), f"{user}|{exp}|{stamp}".encode(), hashlib.sha256).hexdigest()
    return f"{user}|{exp}|{stamp}|{sig}"


def check_token(tok):
    """→ (логин, отпечаток) или None."""
    try:
        user, exp, stamp, sig = tok.split("|")
    except (ValueError, AttributeError):
        return None
    good = hmac.new(SECRET.encode(), f"{user}|{exp}|{stamp}".encode(), hashlib.sha256).hexdigest()
    if hmac.compare_digest(sig.encode(), good.encode()) and exp.isdigit() and int(exp) > time.time():
        return user, stamp
    return None


def check_password(pw):
    return bool(ADMIN_PASSWORD) and hmac.compare_digest((pw or "").encode(), ADMIN_PASSWORD.encode())


# ------------------------------------------------------------------ обработчики
_queue_event = threading.Event()


def kick():
    _queue_event.set()


def explain_error(e):
    """Понятное описание ошибки обработки (для страницы задания и журнала)."""
    import errno
    import subprocess
    if isinstance(e, MemoryError):
        return ("не хватило оперативной памяти сервера — уменьшите «Разрешение изображений страниц» или число "
                "обработчиков, либо проверяйте документ частями")
    if isinstance(e, OSError) and e.errno == errno.ENOSPC:
        return "на диске сервера закончилось место — удалите старые задания или увеличьте диск"
    if isinstance(e, PermissionError):
        return f"нет прав на файл {e.filename or ''}: проверьте владельца папки данных ({DATA})".replace("  ", " ")
    if isinstance(e, subprocess.TimeoutExpired):
        return f"этап не уложился в {int(e.timeout or 0)} с и был прерван"
    if isinstance(e, sqlite3.OperationalError) and "locked" in str(e):
        return "база данных занята другой операцией (восстановление из копии?) — перезапустите проверку"
    text = str(e).strip()
    return text if text else e.__class__.__name__


CANCEL = set()                      # задания, которые пользователь попросил остановить


def cancel_job(jid):
    """Остановка задания: из очереди — сразу, выполняющееся — при ближайшей проверке (обычно 1–2 секунды; запрос
    к модели прерывается с разрывом соединения). → 'stopped', 'stopping' или None (задание уже завершено)."""
    with _lock, db() as c:
        if c.execute("UPDATE jobs SET status='failed', error=?, step='Остановлено' WHERE id=? AND status='queued'",
                     ("остановлено пользователем до начала проверки", jid)).rowcount:
            return "stopped"
        row = c.execute("SELECT status,attempt_id FROM jobs WHERE id=?", (jid,)).fetchone()
        if not row or row["status"] != "running":
            return None
        if BUSY.get(jid) != row["attempt_id"]:
            c.execute("UPDATE jobs SET status='failed', error=?, step='Остановлено' WHERE id=?",
                      ("остановлено пользователем (обработчик задания не найден)", jid))
            return "stopped"
        CANCEL.add(jid)
        return "stopping"


MAX_ATTEMPTS = 3                    # столько раз подряд задание может прерваться остановкой службы, потом — «Ошибка»
CANCEL_GRACE = 60                   # с: столько процесс задания может завершаться после «Остановить», потом — принудительно
BATCH_TIMEOUT = 3600                # с: сводка пакета (сравнение версий, пересборка отчетов)
INTERRUPT_REQUEUE = 30             # с: задание, прерванное SIGTERM без остановки службы, возвращается в очередь
EXIT_INTERRUPTED = 75              # код процесса задания: прерван остановкой службы (SIGTERM) — задание вернется в очередь
_SIGNALS = {getattr(signal, n): n for n in ("SIGKILL", "SIGSEGV", "SIGABRT", "SIGBUS", "SIGFPE", "SIGILL", "SIGTERM",
                                            "SIGINT", "SIGHUP", "SIGUSR1") if hasattr(signal, n)}


def _inline():
    """KORREKTOR_JOB_PROCESS=0 — обработка в потоке самого веб-сервера (как раньше; только для отладки)."""
    return os.environ.get("KORREKTOR_JOB_PROCESS", "1").strip().lower() in ("0", "no", "false", "off")


def _process(jid):
    """Задание обрабатывается отдельным процессом (python -m app.worker job N). Разбор PDF (PyMuPDF/MuPDF —
    библиотека на C), картинки страниц, LibreOffice, проход ИИ больше не работают внутри веб-сервера: аварийное
    завершение библиотеки на «трудном» PDF или нехватка памяти завершают только процесс этого задания (оно
    получает понятную ошибку), а служба продолжает работать. Память, занятая обработкой, возвращается системе
    с завершением процесса — веб-сервер не «раздувается» от задания к заданию."""
    job = get_job(jid)
    if not job:
        return
    if _inline():
        _run_job(jid)
    elif _supervise(jid) == "interrupted":
        return                                       # служба останавливается: без уведомлений и сводки пакета
    latest = get_job(jid)
    if not latest or latest["attempt_id"] != job["attempt_id"] or latest["status"] not in ("done", "failed"):
        return                                       # уже удалено или отправлено на повторную проверку
    try:
        from . import notify
        notify.job_event_async(jid)
    except Exception:
        log.exception("уведомления")
    if job.get("batch"):                             # сводка пакета — и при ошибке последнего задания
        try:
            finish_batch(job["batch"])
        except Exception:
            log.exception("сводка пакета %s", job["batch"])
    trim_memory()


def _job_log_line(jid, msg):
    try:
        with open(os.path.join(job_dir(jid), "job.log"), "a", encoding="utf-8") as fh:
            fh.write(f"{dt.datetime.now():%H:%M:%S} {msg}\n")
    except OSError:
        pass


def _spawn(args):
    """Дочерний процесс Python с кодом сервиса. Своя группа процессов: при остановке завершаются и его
    собственные дочерние процессы (extract.py, hunspell)."""
    env = dict(os.environ, KORREKTOR_PARENT_PID=str(os.getpid()), KORREKTOR_DATA=DATA, PYTHONFAULTHANDLER="1")
    if args[0] == "job" and args[1] in BUSY:
        env["KORREKTOR_ATTEMPT_ID"] = str(BUSY[args[1]])
    return subprocess.Popen([sys.executable, "-m", "app.worker"] + [str(a) for a in args], cwd=ROOT,
                            stdin=subprocess.DEVNULL, env=env, start_new_session=True)


def _kill_group(proc):
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass


def _death_reason(rc, cancelled):
    if cancelled:
        return "остановлено пользователем"
    if rc is not None and rc < 0:
        name = _SIGNALS.get(-rc, f"сигнал {-rc}")
        if -rc == getattr(signal, "SIGKILL", 9):
            return ("процесс обработки принудительно завершен (SIGKILL) — чаще всего так система освобождает память, "
                    "когда ее не хватает (проверьте: dmesg | grep -i oom). Уменьшите «Разрешение изображений страниц» "
                    "или «Одновременных заданий», добавьте серверу памяти или проверяйте документ частями")
        if name in ("SIGSEGV", "SIGABRT", "SIGBUS", "SIGFPE", "SIGILL"):
            return (f"аварийное завершение процесса обработки ({name}) — сбой библиотеки разбора PDF на этом файле; "
                    "служба продолжает работать. Пересохраните PDF (например, «Сохранить как» или печать в PDF) "
                    "и загрузите снова")
        return f"процесс обработки завершен сигналом {name}"
    return f"процесс обработки завершился с кодом {rc}, не записав результат — подробности в журнале службы"


def _supervise(jid):
    """→ "interrupted", если процесс задания прерван остановкой службы (задание возвращено в очередь)."""
    job = get_job(jid)
    if not job:
        return None
    attempt = job["attempt_id"]
    try:
        return _supervise_inner(jid, attempt)
    finally:
        with _lock:
            if BUSY.get(jid) == attempt:
                CANCEL.discard(jid)


def _supervise_inner(jid, attempt):
    try:
        os.makedirs(job_dir(jid), exist_ok=True)
        proc = _spawn(["job", jid])
    except OSError as e:
        update_job(jid, expected_attempt=attempt, status="failed", step="Ошибка",
                   error="процесс обработки не запустился: " + explain_error(e),
                   finished=dt.datetime.now().isoformat(timespec="seconds"))
        return None
    cancel_at = None
    try:
        while True:
            try:
                proc.wait(timeout=1)
                break
            except subprocess.TimeoutExpired:
                pass
            if jid in CANCEL and BUSY.get(jid) == attempt:
                if cancel_at is None:                    # мягкая остановка: процесс завершит этап и запишет итог
                    cancel_at = time.time()
                    try:
                        os.kill(proc.pid, signal.SIGUSR1)
                    except OSError:
                        pass
                elif time.time() - cancel_at > CANCEL_GRACE:
                    _kill_group(proc)
    finally:
        _kill_group(proc)                            # оставшиеся дочерние процессы задания
        try:
            proc.wait(5)
        except Exception:  # noqa
            pass
    rc = proc.returncode
    cancelled = jid in CANCEL and BUSY.get(jid) == attempt
    row = get_job(jid)
    if not row or row["attempt_id"] != attempt or row["status"] != "running":
        return None
    if not cancelled and rc in (EXIT_INTERRUPTED, -getattr(signal, "SIGTERM", 15)):
        # остановка службы (systemd шлет SIGTERM всем ее процессам сразу): задание не «ошибка» — оно остается
        # «выполняется», и при запуске служба вернет его в очередь (init_db). Эта попытка не считается падением.
        _job_log_line(jid, "■ Обработка прервана остановкой службы — задание продолжится после ее запуска")
        log.warning("задание %s: обработка прервана остановкой службы", jid)
        with db() as c:
            c.execute("UPDATE jobs SET step=?, attempts=MAX(COALESCE(attempts, 1) - 1, 0) "
                      "WHERE id=? AND attempt_id=? AND status='running'", ("Прервано остановкой службы", jid, attempt))
        # служба не останавливается (процесс задания завершили вручную) — через полминуты задание снова в очереди;
        # при настоящей остановке веб-сервер к этому времени уже завершен
        time.sleep(INTERRUPT_REQUEUE)
        with _lock, db() as c:
            if jid in CANCEL and BUSY.get(jid) == attempt:
                c.execute("UPDATE jobs SET status='failed', step='Остановлено', error='остановлено пользователем' "
                          "WHERE id=? AND attempt_id=? AND status='running'", (jid, attempt))
            else:
                c.execute("UPDATE jobs SET status='queued', progress=0, step='В очереди' "
                          "WHERE id=? AND attempt_id=? AND status='running'", (jid, attempt))
        kick()
        return "interrupted"
    msg = _death_reason(rc, cancelled)
    _job_log_line(jid, ("■ " if cancelled else "✗ ОШИБКА: ") + msg)
    if cancelled:
        log.info("задание %s: остановлено пользователем (процесс завершен принудительно)", jid)
    else:
        log.error("задание %s: %s (код процесса %s)", jid, msg, rc)
    update_job(jid, expected_attempt=attempt, status="failed", error=msg[:500], step="Остановлено" if cancelled else "Ошибка",
               finished=dt.datetime.now().isoformat(timespec="seconds"))
    return None


def finish_batch(batch):
    """Сводка пакета (сравнение версий, сверка реквизитов, пересборка отчетов) — тоже отдельным процессом."""
    from . import batch as batchmod
    if _inline():
        return batchmod.maybe_finish(batch)
    jobs = list_jobs(batch=batch)
    if len(jobs) < 2 or any(j["status"] in ("queued", "running", "uploading") for j in jobs):
        return None
    proc = _spawn(["batch", batch])
    try:
        proc.wait(BATCH_TIMEOUT)
    except subprocess.TimeoutExpired:
        log.error("сводка пакета %s не завершилась за %s с — прервана", batch, BATCH_TIMEOUT)
    finally:
        _kill_group(proc)
        try:
            proc.wait(5)
        except Exception:  # noqa
            pass
    if proc.returncode:
        log.error("сводка пакета %s: процесс завершился с кодом %s", batch, proc.returncode)
    return None


def trim_memory():
    """Возвращает системе освобожденную память кучи (glibc держит ее у процесса)."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except Exception:  # noqa — не Linux/glibc
        pass


def limit_malloc_arenas():
    """glibc заводит до 8 × число ядер «арен» памяти — по одной на поток; в долгоживущем процессе с пулом из
    40 потоков освобожденная память в них оседает, и процесс растет без утечки объектов. Две арены — как
    MALLOC_ARENA_MAX=2 (вызывать до запуска потоков)."""
    if os.environ.get("MALLOC_ARENA_MAX"):
        return
    try:
        ctypes.CDLL("libc.so.6").mallopt(-8, 2)            # M_ARENA_MAX
    except Exception:  # noqa
        pass


def _run_job(jid):
    """Обработка задания (в процессе app.worker или, при KORREKTOR_JOB_PROCESS=0, в потоке веб-сервера)."""
    job = get_job(jid)
    if not job:
        return
    attempt = int(os.environ.get("KORREKTOR_ATTEMPT_ID", job["attempt_id"]))
    if job["attempt_id"] != attempt:
        return

    def write(**kw):
        return update_job(jid, expected_attempt=attempt, **kw)

    d = job_dir(jid)
    with contextlib.ExitStack() as files:
        try:
            os.makedirs(d, exist_ok=True)
            logf = files.enter_context(open(os.path.join(d, "job.log"), "a", encoding="utf-8"))
        except OSError as e:
            write(status="failed", error="журнал задания не открывается: " + explain_error(e), step="Ошибка")
            return
        _run_logged_job(jid, job, d, write, logf)


def _run_logged_job(jid, job, d, write, logf):
    from .pipeline import run
    from .pipeline.common import Cancelled

    wlock = threading.Lock()
    beat = {"t": 0.0, "line": time.time()}
    t_start = time.time()
    stage = {"name": "Запуск", "t": t_start}
    timing = []                                      # длительность этапов → timing.json (для аналитики)

    def touch(now=None):
        now = now or time.time()
        if now - beat["t"] >= 3:                     # признак работы — не чаще раза в 3 секунды
            beat["t"] = now
            try:
                write(beat=now)
            except sqlite3.Error:
                pass

    def jlog(msg):
        line = f"{dt.datetime.now():%H:%M:%S} {msg}"
        beat["line"] = time.time()
        with wlock:
            if quiet.is_set():
                return
            try:
                logf.write(line + "\n")
                logf.flush()
            except (OSError, ValueError):             # диск переполнен или журнал уже закрыт — задание не падает
                pass
        log.info("job %s: %s", jid, msg)
        touch()

    def should_stop():
        return jid in CANCEL

    def progress(p, step=""):
        if jid in CANCEL:
            raise Cancelled()
        now = time.time()
        if step and step != stage["name"]:
            jlog(f"  ✓ {stage['name']} — {dur(now - stage['t'])}")
            if step != "Готово":
                jlog(f"▶ {step}")
            stage.update(name=step, t=now)
            timing.append([step, now])
        beat["t"] = now
        write(progress=round(p, 3), step=step, beat=now)

    def status(msg):
        """Строка состояния без записи в журнал (ход ожидания ответа модели)."""
        if jid in CANCEL:
            return
        now = time.time()
        beat["t"] = now
        try:
            write(step=str(msg)[:300], beat=now)
        except sqlite3.Error:
            pass

    quiet = threading.Event()

    def watchdog():
        """Долгий этап без записей в журнал (словарь на тысяче страниц, сборка отчета): раз в минуту — строка
        «этап идет N мин», чтобы было видно, на чем задание и сколько оно на этом этапе."""
        while not quiet.wait(5):
            now = time.time()
            if now - beat["line"] >= 60:
                jlog(f"  … этап «{stage['name']}» идет {dur(now - stage['t'])}")

    write(status="running", progress=0.01, step="Запуск", beat=t_start,
          started=dt.datetime.now().isoformat(timespec="seconds"), error="")
    threading.Thread(target=watchdog, daemon=True, name=f"job-{jid}-watchdog").start()
    try:
        st = load_settings()
        try:
            options = json.loads(job.get("settings") or "{}")
            if not isinstance(options, dict):
                raise TypeError
            st.update(options)
        except (ValueError, TypeError):
            jlog("⚠ настройки задания повреждены — используются общие настройки")
        from .pipeline import office
        source = office.checked_source(d, job)
        st.update(_source_name=os.path.basename(source), _source_sha256=job.get("source_sha256") or "")
        prov = st.get("ai_provider")
        use_ai = st.get("mode") == "rules_ai" or (st.get("mode", "auto") == "auto" and prov not in (None, "", "none"))
        jlog(f"■ Задание № {jid}: «{job.get('filename')}», " + f"{(job.get('size') or 0) / 2 ** 20:.1f}".replace(".", ",")
             + f" МБ — Корректор {VERSION_FULL}, процесс {os.getpid()}")
        jlog(f"Профиль «{st.get('profile')}», режим «{st.get('mode')}», проходы: {', '.join(st.get('passes') or []) or '—'}; "
             + (f"ИИ: {prov}, модель {st.get('ai_model')}" if use_ai and prov not in (None, "", "none")
                else "ИИ: не используется"))
        jlog(f"▶ {stage['name']}")
        state = run.process(d, job["name"], st, jlog, progress, jid, status=status, should_stop=should_stop)
        v = state["verify"]
        jlog(f"■ Готово за {dur(time.time() - t_start)}: замечаний в отчете {v.get('count', 0)}, машинная проверка "
             f"{v.get('passed', 0)}/{v.get('total', 0)}" + ("" if v.get("ok") else " — отчет не принят"))
        _save_timing(d, timing)
        write(status="done", progress=1, step="Готово", pages=state["pages"],
              findings=v.get("count", 0), verify_ok=1 if v.get("ok") else 0,
              verify_score=f"{v.get('passed', 0)}/{v.get('total', 0)}", error=v.get("error") or "",
              finished=dt.datetime.now().isoformat(timespec="seconds"), beat=time.time())
    except Cancelled:
        jlog(f"■ Остановлено пользователем на этапе «{stage['name']}» через {dur(time.time() - t_start)} после запуска")
        write(status="failed", error="остановлено пользователем", step="Остановлено",
              finished=dt.datetime.now().isoformat(timespec="seconds"))
    except BaseException as e:  # любая ошибка (и MemoryError) завершает задание с понятной причиной
        msg = explain_error(e)
        jlog(f"✗ ОШИБКА на этапе «{stage['name']}»: {msg}")
        jlog("Подробности для администратора:\n" + traceback.format_exc())
        try:
            write(status="failed", error=f"{msg} (этап «{stage['name']}»)"[:500], step="Ошибка",
                  finished=dt.datetime.now().isoformat(timespec="seconds"))
        except Exception:
            log.exception("задание %s: статус ошибки не записан", jid)
        if not isinstance(e, Exception):
            raise                                    # KeyboardInterrupt, SystemExit — не глотаются
    finally:
        with wlock:
            quiet.set()
        CANCEL.discard(jid)


def _save_timing(d, timing):
    try:
        end = time.time()
        rows = [{"step": st, "sec": round((timing[i + 1][1] if i + 1 < len(timing) else end) - t0, 2)}
                for i, (st, t0) in enumerate(timing)]
        write_json_atomic(os.path.join(d, "timing.json"), rows)
    except Exception:
        log.exception("timing.json")


PAUSED = threading.Event()          # пауза очереди: восстановление из резервной копии
RESTORING = threading.Event()       # идет замена данных и базы: веб-запросы ждут (между копированием базы и миграцией
                                    # схема может быть старой — чтение новых столбцов завершилось бы ошибкой)
BUSY = {}                           # задание → номер попытки, которой принадлежит обработчик
_activity = threading.Condition()
_active = 0


@contextlib.contextmanager
def service_activity():
    """Допуск запросов и фоновых пересборок. Блокировка не удерживается во время самой работы."""
    global _active
    with _activity:
        admitted = not PAUSED.is_set()
        if admitted:
            _active += 1
    try:
        yield admitted
    finally:
        if admitted:
            with _activity:
                _active -= 1
                if not _active:
                    _activity.notify_all()


def pause_service(wait):
    """Закрываем вход и даем уже принятым запросам закончиться до страховочной копии."""
    with _lock, _activity:
        PAUSED.set()
    with _activity:
        if not _activity.wait_for(lambda: not _active, timeout=min(2, wait)):
            raise RuntimeError("Есть незавершенные запросы. Дождитесь сохранения изменений и повторите восстановление")


def worker_loop():
    while True:
        jid = None
        if PAUSED.is_set():
            time.sleep(1)
            continue
        try:
            with _lock:
                with db() as c:
                    r = None if PAUSED.is_set() else next(
                        (row for row in c.execute("SELECT id,attempt_id FROM jobs WHERE status='queued' ORDER BY id")
                         if row["id"] not in BUSY), None)
                    if r and c.execute("UPDATE jobs SET status='running', attempts=COALESCE(attempts, 0)+1, "
                                       "attempt_id=attempt_id+1 "
                                       "WHERE id=? AND status='queued'", (r["id"],)).rowcount:
                        jid = r["id"]
                        attempt = r["attempt_id"] + 1
                if jid:                              # только после фиксации записи, под блокировкой cancel_job
                    BUSY[jid] = attempt
        except sqlite3.Error:
            log.exception("очередь заданий")
            time.sleep(5)
            continue
        if jid:
            try:
                _process(jid)
            except Exception:  # поток-обработчик не должен завершаться
                log.exception("обработчик: задание %s", jid)
                try:
                    with db() as c:                  # итог, уже записанный процессом задания, не затирается
                        c.execute("UPDATE jobs SET status='failed', error=?, step='Ошибка' WHERE id=? AND "
                                  "status='running' AND attempt_id=?", ("внутренняя ошибка обработчика", jid, attempt))
                except Exception:  # noqa
                    pass
            finally:
                with _lock:
                    if BUSY.get(jid) == attempt:
                        BUSY.pop(jid)
                        CANCEL.discard(jid)
            continue
        _queue_event.wait(5)
        _queue_event.clear()


def expired_jobs(st, now=None):
    """Задания старше срока хранения. Документ на согласовании (взят в работу, возвращен, ждет утверждения)
    не удаляется, пока согласование не завершено."""
    days = int(st.get("retention_days") or 0)
    if not days:
        return []
    limit = ((now or dt.datetime.now()) - dt.timedelta(days=days)).isoformat()
    out = []
    for j in list_jobs(100000):
        if j["status"] not in ("done", "failed") or (j.get("finished") or j["created"]) >= limit:
            continue
        if st.get("workflow_enabled") and (j.get("wf_state") or "") in ("review", "returned", "approved"):
            continue
        out.append(j)
    return out


def delete_expired(job):
    """Повторно проверяем срок и версию в той же операции, что и захват задания для удаления."""
    jid = job["id"]
    with state_lock(jid):
        with _lock:
            st = load_settings()
            days = int(st.get("retention_days") or 0)
            if not days or PAUSED.is_set() or jid in BUSY:
                return False
            limit = (dt.datetime.now() - dt.timedelta(days=days)).isoformat()
            with db() as c:
                changed = c.execute(
                    "UPDATE jobs SET status='deleting', attempt_id=attempt_id+1 "
                    "WHERE id=? AND status=? AND status IN ('done','failed') AND generation+restore_base=? AND revision=? "
                    "AND created IS ? AND finished IS ? AND COALESCE(NULLIF(finished,''),created) < ? "
                    "AND (?=0 OR COALESCE(wf_state,'') NOT IN ('review','returned','approved'))",
                    (jid, job["status"], edit_generation(job), job["revision"], job["created"], job.get("finished"),
                     limit, bool(st.get("workflow_enabled")))).rowcount
        if not changed:
            return False
        delete_job(jid)
        return True


def memory_loop():
    """Раз в минуту — вернуть системе память, занятую рисованием страниц в веб-сервере (см. release_pdf_memory)."""
    from .pipeline.common import release_pdf_memory
    while True:
        time.sleep(60)
        try:
            release_pdf_memory()
        except Exception:
            log.exception("освобождение памяти")


def cleanup_loop():
    while True:
        if PAUSED.is_set():                          # идет восстановление из копии — не удалять задания
            time.sleep(60)
            continue
        try:
            for j in expired_jobs(load_settings()):
                if delete_expired(j):
                    log.info("Удалено устаревшее задание %s", j["id"])
            from . import users
            users.cleanup_audit(int(load_settings().get("audit_days") or 365))
        except Exception:
            log.exception("очистка")
        trim_memory()
        time.sleep(3600)


_started = False


def apply_log_level(st=None):
    """Настройка «Подробность журнала» (действует сразу после сохранения; KORREKTOR_LOG — только до запуска)."""
    lvl = (st or load_settings()).get("log_level") or "INFO"
    logging.getLogger().setLevel(getattr(logging, lvl, logging.INFO))
    log.setLevel(getattr(logging, lvl, logging.INFO))


def start_workers():
    global _started
    with _lock:
        _claim_service()
        if _started:
            return
        limit_malloc_arenas()
        init_db()
        apply_log_level()
        _started = True
    n = int(load_settings().get("workers") or 1)
    for _ in range(max(1, n)):
        threading.Thread(target=worker_loop, daemon=True).start()
    threading.Thread(target=cleanup_loop, daemon=True).start()
    threading.Thread(target=memory_loop, daemon=True, name="memory").start()
    from . import backup, notify
    threading.Thread(target=notify.digest_loop, daemon=True).start()
    threading.Thread(target=notify.remind_loop, daemon=True).start()
    from . import report_pdf
    report_pdf.start()
    from .pipeline import products
    threading.Thread(target=products.sync_loop, args=(load_settings, log), daemon=True).start()
    threading.Thread(target=backup.loop, daemon=True).start()


def new_batch_id():
    return uuid.uuid4().hex[:10]
