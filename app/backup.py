"""Автоматическое резервное копирование по расписанию: архив папки данных (+ korrektor.env) в заданную папку,
например на сетевой диск. Хранится заданное число последних копий."""
import datetime as dt
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import zlib
from contextlib import closing, contextmanager, suppress
from pathlib import Path

from . import core

ENV_FILE = "/etc/korrektor/korrektor.env"
STATUS = os.path.join(core.DATA, ".backup_status.json")
_running = threading.Lock()
NAME_RE = re.compile(r"^korrektor-(?:auto|upload)-\d{8}-\d{6}(?:-\d{1,3})?\.tgz(?:\.enc)?$")
ANY_NAME_RE = re.compile(r"^korrektor-[\w-]{1,60}\.tgz(?:\.enc)?$")   # копии из командной строки (korrektor backup) тоже
RESTORE_ITEMS = ("jobs", "batches", "settings.json", "custom_prompt.md", "products.json", ".remind.json")
LEGACY_PROMPT = "opt/korrektor/app/prompts/custom_prompt.md"


def _unique(d, kind, ext=".tgz"):
    """Имя новой копии; две копии в одну секунду (страховочная перед восстановлением) не затирают друг друга."""
    base = f"korrektor-{kind}-{dt.datetime.now():%Y%m%d-%H%M%S}"
    name = base + ext
    n = 1
    while os.path.exists(os.path.join(d, name)) or os.path.exists(os.path.join(d, name + ".part")):
        name = f"{base}-{n}{ext}"
        n += 1
    return name, os.path.join(d, name)


def password(st=None):
    """Пароль шифрования копий: из настроек или из переменной KORREKTOR_BACKUP_PASSWORD (командная строка)."""
    return os.environ.get("KORREKTOR_BACKUP_PASSWORD") or (st or core.load_settings()).get("backup_password") or ""


class _Plain:
    """Путь к расшифрованной копии на время работы (для незашифрованной — сам файл); временный файл удаляется."""

    def __init__(self, path, st=None):
        self.path, self.st, self.tmp = path, st, None

    def __enter__(self):
        from . import crypt
        if not crypt.is_encrypted(self.path):
            return self.path
        try:
            # расшифрованная копия — на локальный диск сервера (папка данных; «.restore-» не попадает в копии),
            # а не рядом с зашифрованной: сетевой диск с копиями не должен видеть открытые данные
            fd, self.tmp = tempfile.mkstemp(prefix=".restore-decrypt-", suffix=".tgz", dir=core.DATA)   # 0600
            os.close(fd)
            crypt.decrypt_file(self.path, self.tmp, password(self.st))
        except Exception:
            if self.tmp and os.path.exists(self.tmp):
                os.remove(self.tmp)
            raise
        return self.tmp

    def __exit__(self, *a):
        if self.tmp and os.path.exists(self.tmp):
            os.remove(self.tmp)


def target_dir(st):
    return os.path.normpath(st.get("backup_dir") or "/var/backups/korrektor")


def _check_destination(d):
    data, dest = os.path.realpath(core.DATA), os.path.realpath(d)
    if os.path.commonpath([data, dest]) == dest:
        raise ValueError("Папка копий не должна совпадать с папкой данных или содержать ее")
    if any(os.path.commonpath([os.path.join(data, item), dest]) == os.path.join(data, item)
           for item in RESTORE_ITEMS):
        raise ValueError("Папка копий не должна находиться внутри восстанавливаемых данных")
    return data, dest


def _manifest(con):
    """Список, соответствующий конкретному снимку SQLite, включая базы до добавления хеша исходника."""
    columns = {r[1] for r in con.execute("PRAGMA table_info(jobs)")}
    if not {"id", "status", "filename"} <= columns:
        raise ValueError("в базе нет таблицы заданий или отсутствуют обязательные поля")
    optional = ("source_name", "source_sha256", "size", "error", "attempt_id", "generation", "revision",
                "report_revision", "wf_state", "wf_digest")
    fields = ["id", "status", "filename"] + [k for k in optional if k in columns]
    return {str(row[0]): dict(zip(fields, row)) for row in con.execute("SELECT " + ",".join(fields) + " FROM jobs")}


def _incomplete_upload(job):
    # init_db переводит незавершенную загрузку в failed. Это относится и к уже восстановленным базам.
    return job["status"] == "uploading" or (job["status"] == "failed" and job.get("error") == core.INTERRUPTED_UPLOAD)


def _check_jobs(members, root, jobs):
    """Сверяем пути по номерам, а не только общее количество папок."""
    from .pipeline.office import OFFICE_EXT
    prefix = root + "/jobs/"
    files = set()
    for m in members:
        if not m.name.startswith(prefix):
            continue
        rel = m.name[len(prefix):]
        jid = rel.split("/", 1)[0]
        if jid not in jobs:
            raise ValueError(f"в архиве папка задания {jid} без записи в базе")
        if m.isfile() or m.islnk():
            files.add(rel)
    for jid, job in jobs.items():
        status = job["status"]
        if _incomplete_upload(job) or status == "deleting" or (status == "failed" and not job.get("source_name")):
            continue  # возможен обрыв загрузки до записи первого байта
        ext = os.path.splitext(job["filename"] or "")[1].lower()
        src = job.get("source_name") or "source" + (ext if ext in OFFICE_EXT else ".pdf")
        if src not in {"source" + ext for ext in (*OFFICE_EXT, ".pdf")} or f"{jid}/{src}" not in files:
            raise ValueError(f"в архиве нет исходного документа задания {jid}")
        if status == "done" and f"{jid}/state.json" not in files:
            raise ValueError(f"в архиве нет state.json готового задания {jid}")
    return files


def status():
    try:
        with open(STATUS, encoding="utf-8") as fh:
            value = json.load(fh)
            return value if isinstance(value, dict) and isinstance(value.get("checks", {}), dict) else {}
    except (OSError, ValueError):
        return {}


def _save_status(**kw):
    s = status()
    s.update(kw)
    core.write_json_atomic(STATUS, s, indent=1)


def _state_outputs(state, jid):
    from . import reports
    try:
        reports.validate_state(state)
    except reports.Conflict as exc:
        raise ValueError(f"задание {jid}: {exc}") from exc
    verify = state.get("verify", {})
    files = verify.get("files", {}) if isinstance(verify, dict) else None
    if not isinstance(files, dict) or any(not isinstance(name, str) or not name for name in files.values()):
        raise ValueError(f"поврежден список файлов отчета задания {jid}")
    return files


def _safety_states(tar, dbcopy, arc, jobs):
    """Страховочная копия перед восстановлением. Потерянные выгрузки можно собрать из решений заново."""
    from . import reports

    def add(name, data):
        item = tarfile.TarInfo(name)
        item.size, item.mode, item.mtime = len(data), 0o600, int(time.time())
        tar.addfile(item, io.BytesIO(data))

    files = {m.name for m in tar.getmembers() if m.isfile() or m.islnk()}
    rebuild = []
    for jid, job in jobs.items():
        if job["status"] != "done":
            continue
        path = os.path.join(core.job_dir(jid), "state.json")
        if not os.path.isfile(path) or os.path.islink(path):
            raise ValueError(f"нет state.json готового задания {jid}")
        with open(path, "rb") as fh:
            raw = fh.read()
        state = json.loads(raw)
        prefix = f"{arc}/jobs/{jid}/"
        outputs = _state_outputs(state, jid)
        missing = {key for key, name in outputs.items() if prefix + name not in files}
        if state.get("report_base") and not reports.locked(job):
            # Поврежденную выгрузку открытого задания можно пересобрать так же, как пропавшую.
            for key, name in outputs.items():
                if key not in missing:
                    try:
                        with open(os.path.join(core.job_dir(jid), name), "rb") as file:
                            reports.check_export(file, key, state.get("output_sha256", {}).get(key))
                    except (OSError, reports.Conflict):
                        missing.add(key)
        if missing:
            # Сохраняем исходный state отдельно. В штатной части архива остаются все решения
            # и ссылки на реально сохраненные выгрузки. Рабочие файлы и БД не меняются.
            if (reports.locked(job) or not missing <= {"docx", "xlsx", "csv", "json", "pdf_annot", "docx_review"}
                    or not state.get("report_base") or not isinstance(state.get("meta"), dict)
                    or prefix + "dump.json" not in files):
                raise ValueError(f"нельзя восстановить недостающие отчеты задания {jid} из страховочной копии")
            add(f"{arc}/.safety-original/{jid}.json", raw)
            state["verify"]["files"] = {key: name for key, name in outputs.items() if key not in missing}
            for key in missing:
                state.get("output_sha256", {}).pop(key, None)
            state["verify"]["ok"] = False
            raw = json.dumps(state, ensure_ascii=False, indent=1).encode("utf-8")
            rebuild.append((jid,))
        add(prefix + "state.json", raw)
    if rebuild:
        con = sqlite3.connect(dbcopy)
        try:
            with con:
                con.executemany("UPDATE jobs SET report_revision=-1,verify_ok=0 WHERE id=?", rebuild)
        finally:
            con.close()
        core.log.warning("Страховочная копия: после восстановления нужна пересборка отчетов для %d заданий", len(rebuild))


def _snapshot(dbcopy, plain, arc, flt, encrypted, safety):
    """Изменение решений во время упаковки не должно смешать файлы одного состояния с базой другого."""
    for _ in range(3):
        _db_copy(core.DB_FILE, dbcopy)
        con = sqlite3.connect(dbcopy)
        try:
            jobs = _manifest(con)
        finally:
            con.close()
        # Запись новой версии в SQLite предшествует записи state.json. Дожидаемся такого редактора
        # до обхода файлов, не удерживая его блокировку при сжатии или записи на сетевой диск.
        for jid, job in jobs.items():
            if job.get("revision") != job.get("report_revision"):
                with core.state_lock(jid):
                    pass
        with tarfile.open(plain, "w:gz", compresslevel=6) as tar:
            _add_tree(tar, core.DATA, arc, lambda ti, jobs=jobs: flt(ti, jobs))
            if safety:
                _safety_states(tar, dbcopy, arc, jobs)
            with core.db() as live:
                current = _manifest(live)
            # Новые загрузки после снимка уже исключены фильтром. Прогресс и время работы не сравниваем.
            if any(current.get(jid) != job for jid, job in jobs.items()):
                core.log.info("Задания изменились при копировании, повторяю снимок")
                continue
            _check_jobs(tar.getmembers(), arc, jobs)
            tar.add(dbcopy, arcname=f"{arc}/korrektor.db")
            if os.access(ENV_FILE, os.R_OK):
                _add_env(tar, encrypted=encrypted)
        return
    raise RuntimeError("Задания меняются во время копирования. Прежние архивы сохранены, повторите попытку")


@contextmanager
def _archive_guard(lock):
    """Планировщик, ручное копирование и CLI не должны ротировать архивы во время восстановления."""
    import fcntl
    busy = "резервное копирование или восстановление уже выполняется"
    if not lock.acquire(blocking=False):
        raise RuntimeError(busy)
    try:
        with open(os.path.join(core.DATA, ".backup.lock"), "a") as fh:
            try:
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError(busy) from exc
            yield
    finally:
        lock.release()


def run(st=None, reason="расписание", rotate=True, *, safety=False):
    """Создает архив. → путь к архиву. Исключение — при ошибке (текст попадает в статус)."""
    with _archive_guard(_running):
        return _run(st or core.load_settings(), reason, rotate, safety)


def _run(st, reason, rotate, safety):
    try:
        d = target_dir(st)
        data_real, dest_real = _check_destination(d)
        os.makedirs(d, exist_ok=True)
        pw = password(st)
        name, path = _unique(d, "auto", ".tgz.enc" if pw else ".tgz")
        tmp = path + ".part"
        pages = bool(st.get("backup_include_pages"))
        arc = os.path.basename(data_real) or "data"
        prefix = arc + "/jobs/"

        def flt(ti, jobs):
            p = ti.name
            if p.startswith(prefix):
                jid, _, filename = p[len(prefix):].partition("/")
                job = jobs.get(jid)
                if job is None:
                    return None                         # новое задание появилось уже после снимка базы
                if safety and job["status"] == "done" and filename == "state.json":
                    return None                         # добавим в _safety_states после проверки наличия выгрузок
                if (_incomplete_upload(job) and filename == job.get("source_name") and ti.isfile()
                        and job.get("size") and ti.size != job["size"]):
                    return None                         # не сохраняем обрывок документа как загруженный файл
            if not pages and re.search(r"/pages(/|$)", p):
                return None
            if p.endswith((".tmp", ".part", "korrektor.db", "korrektor.db-journal", "korrektor.db-wal", "korrektor.db-shm",
                           "/.secret", "/.admin_totp.json", "/.state.lock")) or re.search(r"/\.[^/]*\.lock$", p) \
                    or "/__pycache__" in p or "/.restore-" in p:   # ключ подписи сеансов в копию не кладется
                return None                             # базу добавляем отдельно — согласованной копией
            full = os.path.realpath(os.path.join(os.path.dirname(data_real), p))
            if full == dest_real or full.startswith(dest_real + os.sep):
                return None                             # папка копий внутри данных — не копировать саму себя
            return ti
        # При шифровании открытые данные (включая снимок SQLite) никогда не попадают на сетевой диск.
        with core.private_umask(), tempfile.TemporaryDirectory(prefix=".restore-backup-", dir=core.DATA) as stage:
            dbcopy = os.path.join(stage, "korrektor.db")
            plain = os.path.join(stage, "plain.tgz") if pw else tmp
            _snapshot(dbcopy, plain, arc, flt, bool(pw), safety)
            if pw:
                from . import crypt
                crypt.encrypt_file(plain, tmp, pw)
        # Проверяем именно записанный архив, включая расшифровку, исходники и все файлы отчетов.
        # До успешной проверки новый файл не виден в списке и ни одна старая копия не удаляется.
        check = verify(tmp, st, record=False)
        if not check["ok"]:
            raise ValueError("новая копия не прошла проверку: " + "; ".join(check["errors"]))
        if check["encrypted"] != bool(pw):
            raise ValueError("формат новой копии не соответствует настройкам шифрования")
        os.replace(tmp, path)
        size = os.path.getsize(path)
        digest = sha256(path)
        with open(path + ".sha256", "w") as fh:
            fh.write(f"{digest}  {name}\n")
        os.chmod(path + ".sha256", 0o640)
        keep = int(st.get("backup_keep") or 14)
        files = sorted((f for f in os.listdir(d) if f != name and f.startswith("korrektor-auto-") and NAME_RE.match(f)),
                       key=lambda f: os.path.getmtime(os.path.join(d, f)))
        for f in (files[:max(0, len(files) + 1 - keep)] if keep > 0 and rotate else []):
            for x in (f, f + ".sha256"):
                try:
                    os.remove(os.path.join(d, x))
                except OSError:
                    pass
        _save_status(last=dt.datetime.now().isoformat(timespec="seconds"), file=path, size=size, error="",
                     reason=reason, day=dt.date.today().isoformat())
        core.log.info("Резервная копия: %s (%s байт)", path, size)
        return path
    except Exception as e:
        _save_status(error=f"{dt.datetime.now():%d.%m %H:%M}: {e}", day=dt.date.today().isoformat())
        core.log.exception("резервное копирование")
        raise
    finally:
        try:
            if "tmp" in locals() and os.path.exists(tmp):
                os.remove(tmp)
        except OSError:
            pass


SNAPSHOT_MAX = 16 * 1024 * 1024


def _add_tree(tar, root, arc, flt):
    """Папка данных в архив. tar.add(папка) прерывал всю копию, если файл исчез или был заменен во время
    архивации (работающее задание, очистка старых заданий): такие файлы пропускаются, а размер берется у уже
    открытого файла. Фильтр применяется ДО открытия файла: открыть и закрыть файл базы (korrektor.db, -wal, -shm)
    нельзя — POSIX снимает при этом блокировки SQLite всего процесса, и запись в базу теряется."""
    root = os.path.abspath(root)
    added = set()

    def read_error(exc, path=None):
        # Исчезновение временной папки допустимо. Ошибку чтения рабочих данных
        # нельзя выдавать за пустой каталог и затем удалить последнюю полную копию.
        rel = os.path.relpath(path or exc.filename or root, root)
        if rel == "." or (rel.split(os.sep, 1)[0] in RESTORE_ITEMS
                          and not isinstance(exc, (FileNotFoundError, NotADirectoryError))):
            raise exc

    for dirpath, dirnames, filenames in os.walk(root, onerror=read_error):
        rel = os.path.relpath(dirpath, root)
        darc = arc if rel == "." else f"{arc}/{rel}"
        try:
            ti = flt(tar.gettarinfo(dirpath, arcname=darc))
        except OSError as exc:
            read_error(exc, dirpath)
            dirnames[:] = []
            continue
        if ti is None:
            dirnames[:] = []                         # исключенная папка (картинки страниц, служебные) — целиком
            continue
        tar.addfile(ti)
        dirnames.sort()
        for fn in sorted(filenames):
            full, farc = os.path.join(dirpath, fn), f"{darc}/{fn}"
            try:
                meta = tar.gettarinfo(full, arcname=farc)         # только сведения о файле (lstat), без открытия
                if meta is None:                                  # например, сокет
                    continue
                if meta.islnk() and meta.linkname not in added:
                    # tarfile запоминает inode до применения фильтра. Предыдущее имя
                    # могло быть пропущено, тогда нужна обычная запись с содержимым.
                    info = os.lstat(full)
                    tar.inodes.pop((info.st_ino, info.st_dev), None)
                    meta = tar.gettarinfo(full, arcname=farc)
                if flt(meta) is None:
                    continue
                if meta.islnk():                      # жесткие ссылки на исходники демо-заданий
                    tar.addfile(meta)
                    continue
                if not meta.isfile():                # FIFO, сокет, устройство — не копируются (и не «зависают»)
                    continue
                with open(full, "rb") as fh:
                    ti = tar.gettarinfo(arcname=farc, fileobj=fh)
                    ti = flt(ti) if ti is not None else None
                    if ti is None or not ti.isfile():
                        continue
                    if ti.size <= SNAPSHOT_MAX:      # небольшой файл — снимком в памяти: его могут переписать на месте
                        data = fh.read()
                        ti.size = len(data)
                        tar.addfile(ti, io.BytesIO(data))
                    else:                            # исходные документы и т. п. — не меняются после загрузки
                        tar.addfile(ti, fh)
                    added.add(farc)
            except (FileNotFoundError, NotADirectoryError):
                continue                             # файл удалили во время архивации


SECRET_ENV = ("KORREKTOR_SECRET", "KORREKTOR_ADMIN_PASSWORD", "KORREKTOR_BACKUP_PASSWORD")


def _add_env(tar, encrypted):
    """korrektor.env в копию: в зашифрованную — целиком; в незашифрованную — без ключа подписи сеансов и пароля
    администратора (при восстановлении с --with-env они берутся из текущего файла)."""
    import io
    with open(ENV_FILE, encoding="utf-8") as fh:
        text = fh.read()
    if not encrypted:
        text = "\n".join(f"# {ln.split('=', 1)[0]}=… (не хранится в незашифрованной копии)"
                          if ln.split("=", 1)[0].strip().removeprefix("export ").strip() in SECRET_ENV else ln for ln in text.splitlines()) + "\n"
    data = text.encode("utf-8")
    ti = tarfile.TarInfo("etc/korrektor.env")
    ti.size, ti.mode, ti.mtime = len(data), 0o600, int(time.time())
    tar.addfile(ti, io.BytesIO(data))


def listing(st=None):
    st = st or core.load_settings()
    d = target_dir(st)
    try:
        names = [f for f in os.listdir(d) if ANY_NAME_RE.match(f)]
    except OSError:
        return []
    rows = []
    for f in names:
        try:                                         # копию могли удалить (ротация) между списком и чтением размера
            s = os.stat(os.path.join(d, f))
        except OSError:
            continue
        rows.append((s.st_mtime, f, s.st_size))
    rows.sort(reverse=True)
    checks = status().get("checks", {})
    return [{"name": f, "size": size, "check": checks.get(f),
             "time": dt.datetime.fromtimestamp(mt).isoformat(timespec="minutes")} for mt, f, size in rows]


def path_of(name, st=None):
    """Полный путь копии по имени из папки копий. None — имя недопустимо или файла нет."""
    if not ANY_NAME_RE.match(name or ""):
        return None
    p = os.path.join(target_dir(st or core.load_settings()), name)
    return p if os.path.isfile(p) else None


def sha256(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _matches(path, side):
    # Для сравнения нужен только первый столбец. Повреждение кодировки
    # сопроводительного файла не должно прерывать запрос проверки исключением.
    with open(side, "rb") as fh:
        expected = (fh.read(256).split() or [b""])[0]
    return len(expected) == 64 and sha256(path).encode("ascii") == expected


def _root(names):
    """Папка данных внутри архива: «korrektor/…» (автокопия) или «var/lib/korrektor/…» (korrektor backup)."""
    roots = sorted({n[:-len("/korrektor.db")] for n in names if n.endswith("/korrektor.db")}, key=len)
    return roots[0] if roots else None


def _unsafe(m):
    n = m.name
    return n.startswith("/") or ".." in n.split("/") or "\\" in n


def _in_scope(m, root):
    """Восстанавливаются только обычные файлы и папки данных; ссылки и устройства из архива пропускаются."""
    if _unsafe(m) or not m.name.startswith(root + "/"):
        return False
    if m.islnk():                                     # жесткая ссылка на файл того же архива (tar хранит так повторы)
        ln = m.linkname
        return ln.startswith(root + "/") and ".." not in ln.split("/")
    return m.isfile() or m.isdir()


def verify(path, st=None, *, record=True):
    """Проверка целостности копии без восстановления (зашифрованная — расшифровывается во временный файл).
    → словарь: ok, errors, сведения."""
    from . import crypt
    path = os.fspath(path)
    res = {"ok": False, "errors": [], "file": os.path.basename(path), "size": 0,
           "checked": dt.datetime.now().isoformat(timespec="seconds"), "encrypted": crypt.is_encrypted(path)}
    side = path + ".sha256"
    try:
        res["size"] = os.path.getsize(path)
        if os.path.exists(side):
            res["sha256"] = "совпадает" if _matches(path, side) else "НЕ совпадает"
            if res["sha256"] != "совпадает":
                res["errors"].append("контрольная сумма не совпадает — файл поврежден или изменен")
        if not res["errors"]:
            with _Plain(path, st) as plain:
                _verify_tar(plain, res)
    except crypt.CryptoError as e:
        res["errors"].append(str(e))
    except OSError as e:
        res["errors"].append(f"файл копии не читается: {e}")
    res["ok"] = not res["errors"]
    if not record:
        return res
    try:
        checks = status().get("checks", {})
        checks[res["file"]] = {"ok": res["ok"], "time": res["checked"], "errors": res["errors"][:3]}
        _save_status(checks=dict(list(checks.items())[-50:]))
    except Exception:  # noqa
        pass
    return res


def _verify_contents(tar, members, root, jobs):
    from . import reports
    files = _check_jobs(members, root, jobs)
    prefix = root + "/jobs/"
    dumps, exports, approved = {}, {}, {}
    empty = {m.name[len(prefix):] for m in members if m.name.startswith(prefix) and m.isfile() and not m.size}
    for m in members:
        if m.name == root + "/settings.json":
            try:
                with tar.extractfile(m) as fh:
                    st = json.load(fh)
                if not isinstance(st, dict):
                    raise TypeError
                version = int(st.get("_version") or 0)
                if not 0 <= version <= core.SETTINGS_VERSION:
                    raise ValueError
            except (ValueError, TypeError, OverflowError) as exc:
                raise ValueError("файл настроек поврежден или имеет неподдерживаемую версию") from exc
        if not m.name.startswith(prefix) or not (m.isfile() or m.islnk()):
            continue
        jid, _, name = m.name[len(prefix):].partition("/")
        job = jobs[jid]
        if name == job.get("source_name") and job.get("source_sha256"):
            h = hashlib.sha256()
            with tar.extractfile(m) as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            if h.hexdigest() != job["source_sha256"]:
                raise ValueError(f"поврежден исходник задания {jid}")
        if name == "state.json" and job["status"] == "done":
            with tar.extractfile(m) as fh:
                state = json.load(fh)
            outputs = _state_outputs(state, jid)
            if any(f"{jid}/{fn}" not in files for fn in outputs.values()):
                raise ValueError(f"в архиве отсутствуют файлы отчета задания {jid}")
            if any(f"{jid}/{fn}" in empty for fn in outputs.values()):
                raise ValueError(f"в архиве пустой файл отчета задания {jid}")
            if state.get("report_base"):
                if f"{jid}/dump.json" not in files:
                    raise ValueError(f"отсутствует dump.json задания {jid}")
                dumps[f"{prefix}{jid}/dump.json"] = reports.dump_requirements(state)
                if state["verify"].get("ok") and not outputs.get("docx"):
                    raise ValueError(f"нет отчета DOCX задания {jid}")
            if not job.get("wf_digest") or not reports.locked(job):
                for kind, fn in outputs.items():
                    expected = state.get("output_sha256", {}).get(kind)
                    if expected or kind in ("docx", "docx_review"):
                        exports[f"{prefix}{jid}/{fn}"] = (kind, expected)
            if reports.locked(job):
                # Согласования до появления контрольных сумм не имеют исходного отпечатка.
                if job.get("wf_digest"):
                    if reports.dirty(job):
                        raise ValueError(f"не совпадают версии согласованного отчета задания {jid}")
                    approved[jid] = reports.approval_parts(job, state)
                elif job.get("source_sha256") and "wf_digest" in job:
                    raise ValueError(f"отсутствует контрольная сумма согласованного отчета задания {jid}")

    # Второй проход в порядке архива. В один момент нужен только один старый DOCX
    # или извлеченный текст одного задания, остальные файлы сверяем по блокам.
    hashes = {f"{prefix}{jid}/{name}": None for jid, (_, names) in approved.items() for name in names}
    for m in members:
        if m.name not in hashes and m.name not in dumps and m.name not in exports:
            continue
        try:
            with tar.extractfile(m) as fh:
                if m.name in dumps:
                    reports.check_dump(fh, dumps[m.name])
                elif m.name in hashes:
                    hashes[m.name] = reports.stream_digest(fh)
                else:
                    kind, expected = exports[m.name]
                    if expected:
                        reports.check_export(fh, kind, expected)
                    else:
                        with tempfile.SpooledTemporaryFile(max_size=2**20) as file:
                            shutil.copyfileobj(fh, file)
                            file.seek(0)
                            reports.check_export(file, kind, None)
        except reports.Conflict as exc:
            raise ValueError(f"{m.name}: {exc}") from exc
    for jid, (digest, names) in approved.items():
        for name in names:
            digest.update(hashes[f"{prefix}{jid}/{name}"])
        if digest.hexdigest() != jobs[jid]["wf_digest"]:
            raise ValueError(f"изменен согласованный отчет задания {jid}")


def _verify_tar(path, res):
    try:
        with tarfile.open(path, "r:gz") as tar:
            members = tar.getmembers()
            # Конец tar встречается до контрольной суммы gzip. Прочитать остаток до EOF обязательно.
            while tar.fileobj.read(1 << 20):
                pass
            names = [m.name for m in members]
            root = _root(names)
            if not root:
                res["errors"].append("в архиве нет базы korrektor.db — это не резервная копия Корректора")
                return
            res["root"] = root
            bad = [m.name for m in members if _unsafe(m) or
                   (m.name.startswith(root + "/") and not _in_scope(m, root)) or
                   (m.name == LEGACY_PROMPT and not m.isfile())]
            if bad:
                res["errors"].append(f"в архиве есть недопустимые пути: {', '.join(bad[:3])}")
                return
            if len(set(names)) != len(names):
                raise ValueError("в архиве есть повторяющиеся имена")
            regular = set()
            for item in members:
                if item.islnk() and item.linkname not in regular:
                    raise ValueError("в архиве есть ссылка без исходного файла")
                if item.isfile():
                    regular.add(item.name)
            res["jobs"] = len({n.split("/")[len(root.split("/")) + 1] for n in names
                               if n.startswith(root + "/jobs/") and n.count("/") > root.count("/") + 2})
            res["pages_included"] = any("/pages/" in n for n in names)
            res["env"] = "etc/korrektor.env" in names
            with tempfile.TemporaryDirectory() as tmp:
                db = tar.extractfile(root + "/korrektor.db")
                if db is None:
                    raise tarfile.TarError("korrektor.db в архиве — не файл")
                dbp = os.path.join(tmp, "k.db")
                with open(dbp, "wb") as fh:
                    shutil.copyfileobj(db, fh)
                con = sqlite3.connect(dbp)
                try:
                    chk = con.execute("PRAGMA integrity_check").fetchone()[0]
                    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    res["db_jobs"] = con.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] if "jobs" in tables else 0
                    res["db_users"] = con.execute("SELECT COUNT(*) FROM users").fetchone()[0] if "users" in tables else 0
                    jobs = _manifest(con)
                finally:
                    con.close()
                res["db"] = chk
                if chk != "ok":
                    res["errors"].append(f"база повреждена: {chk[:200]}")
            _verify_contents(tar, members, root, jobs)
    except (tarfile.TarError, OSError, EOFError, zlib.error, sqlite3.Error, ValueError, TypeError, KeyError, AttributeError) as e:
        res["errors"].append(f"архив не читается: {e}")


def _wait_idle(timeout):
    end = time.time() + timeout
    while time.time() < end:
        with core.db() as c:
            fresh = (dt.datetime.now() - dt.timedelta(minutes=10)).isoformat(timespec="seconds")
            running = c.execute("SELECT COUNT(*) FROM jobs WHERE status IN ('running','restarting','deleting') "
                                "OR (status='uploading' AND created>?)",
                                (fresh,)).fetchone()[0]
        if not running and not core.BUSY:
            return True
        time.sleep(1)
    return False


_restoring = threading.Lock()


def _db_copy(src_path, dst_path):
    # Если файл пропал, обычный connect создаст пустую базу и затрет ею рабочую.
    uri = Path(src_path).absolute().as_uri() + "?mode=ro"
    with (closing(sqlite3.connect(uri, uri=True, timeout=30)) as src,
          closing(sqlite3.connect(dst_path, timeout=30)) as dst, dst):
        src.backup(dst)                             # замена «на лету»: открытые соединения видят новые данные


def restore(path, live=True, wait=120, safety_copy=True):
    """Восстановление данных из копии: база, задания, настройки, мастер-промпт, справочники.
    Перед восстановлением — проверка целостности и (live) страховочная копия текущего состояния.
    При любой ошибке на середине все возвращается как было. Ключ подписи сеансов (.secret),
    второй фактор встроенного администратора и состояние копий не трогаются. → словарь с итогом."""
    from . import crypt
    path = os.fspath(path)
    core._claim_service()
    with _archive_guard(_restoring):
        side = path + ".sha256"
        if os.path.exists(side) and not _matches(path, side):
            raise ValueError("копия не прошла проверку: контрольная сумма не совпадает — файл поврежден или изменен")
        try:
            with _Plain(path) as plain:             # зашифрованная копия расшифровывается один раз
                res = _restore(plain, live, wait, safety_copy)
        except crypt.CryptoError as e:
            raise ValueError(f"копия не расшифрована: {e}")
        res["file"] = os.path.basename(path)
        return res


def _migrate_stage(src, legacy_prompt):
    """Отдельный процесс проверяет реальные миграции на распакованных данных, не меняя пути рабочего сервиса."""
    result = subprocess.run(
        [sys.executable, "-B", "-c",
         "import sys; from app import core; core.init_db(legacy_prompt=sys.argv[1]); core.load_settings()",
         legacy_prompt],
        cwd=core.ROOT, env=dict(os.environ, KORREKTOR_DATA=os.path.abspath(src)),
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=180, check=False)
    if result.returncode:
        core.log.error("Ошибка пробной миграции: %s", result.stderr[-1500:])
        raise ValueError("не удалось подготовить базу и настройки из копии")


def _restore_counters(con):
    tables = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    seq = con.execute("SELECT seq FROM sqlite_sequence WHERE name='jobs'").fetchone() if "sqlite_sequence" in tables else None
    epoch = con.execute("SELECT value FROM app_meta WHERE key='restore_epoch'").fetchone() if "app_meta" in tables else None
    return (seq or (0,))[0], (epoch or (0,))[0]


def _prepare_restored_data(src, local):
    """Старые вкладки не должны адресовать другой документ или прежнюю версию того же задания."""
    seq, epoch = 0, 0
    if os.path.exists(core.DB_FILE):
        with core.db() as con:
            seq, epoch = _restore_counters(con)
    con = sqlite3.connect(os.path.join(src, "korrektor.db"))
    try:
        with con:
            src_seq, src_epoch = _restore_counters(con)
            # AUTOINCREMENT не выдаст повторно номер задания, даже если его нет в архиве.
            if seq > src_seq:
                con.execute("DELETE FROM sqlite_sequence WHERE name='jobs'")
                con.execute("INSERT INTO sqlite_sequence(name,seq) VALUES('jobs',?)", (seq,))
            # Старшие биты публичной версии отличают восстановления, младшие — перезапуски.
            # Храним счетчик, даже когда из рабочей базы удалены все задания.
            epoch = max(epoch, src_epoch) + 1
            if epoch >= 1 << 21:
                raise ValueError("Исчерпан диапазон версий для восстановления")
            con.execute("INSERT OR REPLACE INTO app_meta VALUES('restore_epoch',?)", (epoch,))
            con.execute("UPDATE jobs SET restore_base=?", (epoch << 32,))
    finally:
        con.close()

    # Архив может быть с другого компьютера. Страховочная копия должна оставаться
    # доступной по локальному пути и с действующим на этом сервере паролем.
    path = os.path.join(src, "settings.json")
    settings = {}
    if os.path.isfile(path):
        with open(path, encoding="utf-8") as fh:
            settings = json.load(fh)
    settings["backup_dir"] = target_dir(local)
    if local.get("backup_password"):
        settings["backup_password"] = local["backup_password"]
    with core.private_umask():
        core.write_json_atomic(path, settings, indent=1)


def _restore(path, live, wait, safety_copy):
    chk = verify(path)
    if not chk["ok"]:
        raise ValueError("копия не прошла проверку: " + "; ".join(chk["errors"]))
    root = chk["root"]
    safety = None
    try:
        if live:
            core.pause_service(wait)
            if not _wait_idle(wait):
                raise RuntimeError("идет проверка или загрузка документа — дождитесь окончания и повторите")
        local = core.load_settings()
        if safety_copy:
            safety = _run(local, reason="перед восстановлением", rotate=False, safety=True)
        if live:
            core.RESTORING.set()                    # замена файлов и базы: все запросы получают «подождите» (main.guard)
        stage = tempfile.mkdtemp(prefix=".restore-", dir=core.DATA)
        old = os.path.join(stage, "_old")
        moved, db_started, preserve = [], False, False
        os.makedirs(old)
        try:
            with tarfile.open(path, "r:gz") as tar:
                members = [m for m in tar.getmembers() if _in_scope(m, root)]
                for m in members:
                    m.mode = (m.mode | 0o600) & 0o770 if m.isfile() else 0o770
                    m.uid = m.gid = os.getuid() if hasattr(os, "getuid") else 0
                kw = {"filter": "data"} if hasattr(tarfile, "data_filter") else {}
                tar.extractall(os.path.join(stage, "new"), members=members, **kw)
                src = os.path.join(stage, "new", root)
                # В CLI-архивах 1.0–1.1 пользовательский промпт хранился вне каталога данных.
                # Читаем только этот обычный файл, приоритет у новой версии внутри каталога данных.
                prompt = os.path.join(stage, "legacy-prompt.md")
                if root == "var/lib/korrektor" and LEGACY_PROMPT in tar.getnames():
                    with tar.extractfile(LEGACY_PROMPT) as source, open(prompt, "xb") as dest:
                        shutil.copyfileobj(source, dest)
            _migrate_stage(src, prompt)
            _prepare_restored_data(src, local)
            had_db = os.path.exists(core.DB_FILE)
            if had_db:
                _db_copy(core.DB_FILE, os.path.join(old, "korrektor.db"))   # для отката
            for item in RESTORE_ITEMS:              # сначала файлы…
                cur, new = os.path.join(core.DATA, item), os.path.join(src, item)
                had = os.path.lexists(cur)
                moved.append((item, had))           # прерывание возможно сразу при возврате из replace
                if had:
                    os.replace(cur, os.path.join(old, item))
                if os.path.exists(new):
                    os.replace(new, cur)
            # Сбой возможен и при закрытии соединения после фиксации SQLite.
            db_started = True
            _db_copy(os.path.join(src, "korrektor.db"), core.DB_FILE)   # …затем база
            os.makedirs(core.JOBS, exist_ok=True)
            os.makedirs(core.BATCHES, exist_ok=True)
            core._settings_written()
            core.init_db()
            core.load_settings()
            with core.db() as c:
                sample = c.execute("SELECT id FROM jobs WHERE status='done' ORDER BY id LIMIT 1").fetchone()
            if sample and not core.load_state(sample["id"]):
                raise ValueError("не удалось открыть контрольное задание из копии")
        except BaseException:
            core.log.exception("восстановление прервано — возвращаю прежние данные")
            for item, had in reversed(moved):       # откат: прежние файлы на место
                cur = os.path.join(core.DATA, item)
                try:
                    if had and not os.path.lexists(os.path.join(old, item)):
                        continue                    # перенос старых данных не состоялся
                    if os.path.isdir(cur) and not os.path.islink(cur):
                        shutil.rmtree(cur)
                    elif os.path.exists(cur):
                        os.remove(cur)
                    if had:
                        os.replace(os.path.join(old, item), cur)
                except OSError:
                    preserve = True
                    core.log.exception("откат %s", item)
            if db_started:
                try:
                    if had_db:
                        _db_copy(os.path.join(old, "korrektor.db"), core.DB_FILE)
                    else:
                        for suffix in ("-wal", "-shm", "-journal", ""):
                            with suppress(FileNotFoundError):
                                os.remove(core.DB_FILE + suffix)
                except BaseException:
                    preserve = True
                    raise
            raise
        finally:
            core._settings_written()
            if preserve:
                core.log.error("Откат не завершен. Предыдущие данные сохранены в %s", old)
            else:
                shutil.rmtree(stage, ignore_errors=True)
        try:
            from . import analytics
            analytics.decisions_changed()
        except Exception:  # noqa
            pass
        core.log.warning("Данные восстановлены из %s", path)
        return {"file": os.path.basename(path), "jobs": chk.get("db_jobs"), "users": chk.get("db_users"),
                "safety": os.path.basename(safety) if safety else "", "pages": chk.get("pages_included")}
    finally:
        if live:
            core.RESTORING.clear()
            core.PAUSED.clear()
            core.kick()


def save_upload(src):
    """Загруженный администратором архив кладется в папку копий под именем korrektor-upload-…tgz."""
    d = target_dir(core.load_settings())
    _check_destination(d)
    os.makedirs(d, exist_ok=True)
    head = src.read(len(b"KORREKTOR-ENC1\n"))
    src.seek(0)
    _, path = _unique(d, "upload", ".tgz.enc" if head == b"KORREKTOR-ENC1\n" else ".tgz")
    # Не обрезать и не удалять чужую незавершенную загрузку при совпадении имен.
    fd = os.open(path + ".part", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        total = 0
        with os.fdopen(fd, "wb") as fh:
            # Между выбором имени и резервированием .part другая загрузка могла завершиться.
            if os.path.lexists(path):
                raise FileExistsError("Архив с таким именем уже загружен")
            for chunk in iter(lambda: src.read(1 << 20), b""):
                total += len(chunk)
                if total > MAX_UPLOAD:
                    raise ValueError("архив больше 20 ГБ")
                fh.write(chunk)
        os.replace(path + ".part", path)
    except BaseException:
        if os.path.exists(path + ".part"):
            os.remove(path + ".part")
        raise
    return path


MAX_UPLOAD = 20 * 1024 ** 3


def _cli():
    """python -m app.backup verify|restore ФАЙЛ — для korrektor restore (сервис остановлен)."""
    if len(sys.argv) == 2 and sys.argv[1] == "backup":
        print("Резервная копия:", run(reason="командная строка"))
        return
    if len(sys.argv) == 4 and sys.argv[1] == "decrypt":           # для korrektor restore --with-env
        from . import crypt
        try:
            crypt.decrypt_file(sys.argv[2], sys.argv[3], password())
        except crypt.CryptoError as e:
            print("Ошибка:", e)
            sys.exit(1)
        return
    if len(sys.argv) < 3 or sys.argv[1] not in ("verify", "restore"):
        print("использование: python -m app.backup backup | verify ФАЙЛ | restore ФАЙЛ | decrypt ФАЙЛ.enc ФАЙЛ.tgz")
        sys.exit(2)
    path = os.path.abspath(sys.argv[2])
    if sys.argv[1] == "verify":
        r = verify(path)
        for k, v in r.items():
            print(f"{k}: {v}")
        sys.exit(0 if r["ok"] else 1)
    try:
        r = restore(path, live=False, safety_copy="--no-safety" not in sys.argv)
    except Exception as e:  # noqa
        print("Ошибка:", e)
        sys.exit(1)
    print(f"Восстановлено: заданий {r['jobs']}, пользователей {r['users']}"
          + (f"; страховочная копия текущих данных: {r['safety']}" if r["safety"] else ""))



def loop():
    tried = None                                     # день последней попытки — и когда статус не записался (диск полон)
    while True:
        try:
            st = core.load_settings()
            if st.get("backup_enabled"):
                now = dt.datetime.now()
                day = now.date().isoformat()
                if now.hour >= int(st.get("backup_hour", 2) or 0) and status().get("day") != day and tried != day:
                    tried = day                      # иначе при сбое записи статуса архив создавался бы каждые 5 минут
                    try:
                        run(st)
                    except Exception:  # noqa — статус и журнал уже записаны
                        pass
        except Exception:  # noqa
            core.log.exception("расписание резервного копирования")
        time.sleep(300)


if __name__ == "__main__":
    _cli()
