"""Документы Word / LibreOffice → PDF через LibreOffice (soffice --headless)."""
import hashlib
import os
import shutil
import signal
import subprocess
import tempfile
import threading
from pathlib import Path

OFFICE_EXT = (".docx", ".doc", ".odt", ".rtf")
SIGNATURES = {".docx": b"PK\x03\x04", ".odt": b"PK\x03\x04", ".doc": b"\xd0\xcf\x11\xe0", ".rtf": b"{\\rtf"}


def soffice():
    for name in ("soffice", "libreoffice"):
        p = shutil.which(name)
        if p:
            return p
    for p in ("/usr/lib/libreoffice/program/soffice", "/opt/libreoffice/program/soffice",
              "/Applications/LibreOffice.app/Contents/MacOS/soffice"):
        if os.path.exists(p):
            return p
    return None


def is_office(name, data=None):
    ext = os.path.splitext(name.lower())[1]
    if ext not in OFFICE_EXT:
        return False
    return data is None or data[:len(SIGNATURES[ext])] == SIGNATURES[ext]


def find_source(job_dir):
    """Только канонические имена загрузки. В старых заданиях рядом лежат отчеты source.*.docx."""
    for ext in OFFICE_EXT:
        p = os.path.join(job_dir, "source" + ext)
        if os.path.isfile(p) and not os.path.islink(p):
            return p
    return None


def checked_source(job_dir, job):
    """Проверить исходник по записи загрузки. Старые задания не содержат контрольной суммы."""
    name = job.get("source_name") or ""
    if name:
        if name not in {"source" + ext for ext in (*OFFICE_EXT, ".pdf")}:
            raise RuntimeError("Некорректное имя исходного файла")
        path = os.path.join(job_dir, name)
    else:
        filename = (job.get("filename") or "").lower()
        path = None if filename.endswith(".pdf") else find_source(job_dir)
        if not path and filename.endswith(OFFICE_EXT):
            raise RuntimeError("Исходный файл Word не найден")
        path = path or os.path.join(job_dir, "source.pdf")
    if not os.path.isfile(path) or os.path.islink(path):
        raise RuntimeError("Исходный файл не найден")
    if job.get("source_sha256"):
        digest = hashlib.sha256()
        with open(path, "rb") as src:
            for block in iter(lambda: src.read(1024 * 1024), b""):
                digest.update(block)
        if digest.hexdigest() != job["source_sha256"]:
            raise RuntimeError("Исходный файл изменен: контрольная сумма не совпадает с загрузкой")
    return os.path.abspath(path)


def to_pdf(src, dst, timeout=240):
    return convert(src, dst, "pdf", timeout)


def to_docx(src, dst, timeout=240):
    """DOC, ODT, RTF → DOCX (для отчета в режиме рецензирования)."""
    return convert(src, dst, "docx", timeout)


_running = set()                    # запущенные LibreOffice (для kill_running)
_running_lock = threading.Lock()
_slots = threading.BoundedSemaphore(2)   # одновременно в процессе — не больше двух LibreOffice (по сотне МБ каждый)


def _in_job_process():
    """Внутри процесса задания (app.worker) LibreOffice остается в его группе процессов: при «Остановить», аварии
    или нехватке памяти служба завершает группу целиком, и LibreOffice не продолжает работать без присмотра."""
    return bool(os.environ.get("KORREKTOR_PARENT_PID"))


def _descendants(pid):
    """Все потомки процесса (Linux, /proc); на других системах — пустой список."""
    kids = {}
    try:
        names = os.listdir("/proc")
    except OSError:
        return []
    for d in names:
        if not d.isdigit():
            continue
        try:
            with open(f"/proc/{d}/stat") as fh:
                ppid = int(fh.read().rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            continue
        kids.setdefault(ppid, []).append(int(d))
    out, stack = [], [pid]
    while stack:
        for c in kids.get(stack.pop(), []):
            out.append(c)
            stack.append(c)
    return out


def _kill(p, own_group):
    """soffice — обертка (oosplash → soffice.bin): завершается все дерево процессов."""
    if own_group:
        try:
            os.killpg(p.pid, signal.SIGKILL)
            return
        except (ProcessLookupError, PermissionError):
            pass
    for pid in _descendants(p.pid):
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass
    try:
        p.kill()
    except OSError:
        pass


def kill_running():
    """Завершить запущенные преобразования (остановка процесса задания)."""
    with _running_lock:
        items = list(_running)
    for p, own_group in items:
        _kill(p, own_group)


def convert(src, dst, fmt, timeout=240):
    """Конвертирует src в PDF dst. Отдельный профиль LibreOffice на каждый вызов — вызовы не мешают друг другу."""
    exe = soffice()
    if not exe:
        raise RuntimeError("Для проверки документов Word нужен LibreOffice: установите его "
                           "(sudo apt install libreoffice-writer-nogui) или загрузите PDF")
    with _slots:
        return _convert(exe, src, dst, fmt, timeout)


def _check_output(path, fmt):
    """Нулевой код выхода LibreOffice не гарантирует, что создан полный документ."""
    try:
        if fmt == "pdf":
            import pymupdf
            with pymupdf.open(path) as pdf:
                if not pdf.is_pdf or not pdf.page_count or pdf.needs_pass or pdf.is_repaired:
                    raise ValueError
        elif fmt == "docx":
            from docx import Document
            Document(path)
    except MemoryError:
        raise
    except Exception as exc:
        raise RuntimeError(f"LibreOffice создал поврежденный файл {fmt.upper()}") from exc


def _convert(exe, src, dst, fmt, timeout):
    tmp = tempfile.mkdtemp(prefix="korrektor-office-")
    try:
        env = dict(os.environ, HOME=tmp)
        own_group = not _in_job_process()
        profile = (Path(tmp).resolve() / "profile").as_uri()
        p = subprocess.Popen([exe, "--headless", "--norestore", f"-env:UserInstallation={profile}",
                              "--convert-to", fmt, "--outdir", tmp, src], stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, text=True, env=env, start_new_session=own_group)
        item = (p, own_group)
        with _running_lock:
            _running.add(item)
        try:
            out_s, err_s = p.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            _kill(p, own_group)
            p.communicate()
            raise RuntimeError(f"LibreOffice не преобразовал документ за {timeout} с — проверьте файл или загрузите PDF")
        finally:
            with _running_lock:
                _running.discard(item)
        if own_group:                                  # обертка завершилась — оставшиеся процессы LibreOffice тоже
            try:
                os.killpg(p.pid, signal.SIGKILL)
            except (ProcessLookupError, PermissionError):
                pass
        out = list(Path(tmp).glob("*." + fmt))
        if p.returncode or len(out) != 1 or not out[0].is_file() or out[0].is_symlink():
            raise RuntimeError(f"LibreOffice не смог преобразовать документ в {fmt.upper()}: " + (err_s or out_s or "")[-300:])
        _check_output(out[0], fmt)
        shutil.move(out[0], dst)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    return dst
