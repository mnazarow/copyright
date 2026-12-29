"""Версия решений и соответствующий ей отчет. Запись и выдача выполняются под state_lock."""
import hashlib
import json
import os
import zipfile
import zlib

from . import core
from .pipeline import office, run
from .pipeline.common import yo


class Conflict(ValueError):
    """Состояние изменилось со времени открытия страницы."""


def locked(job):
    return job.get("wf_state") in ("approved", "signed")


def dirty(job):
    return job.get("revision", 0) != job.get("report_revision", 0)


def check(job, generation=None, revision=None, edit=True):
    if not job or job.get("status") != "done":
        raise Conflict("Задание не готово. Обновите страницу")
    if (core.edit_generation(job) != (0 if generation is None else generation)
            or (revision is not None and revision != job.get("revision", 0))):
        raise Conflict("После открытия страницы проверка изменилась. Обновите страницу")
    if edit and locked(job):
        raise Conflict("Отчет согласован. Для изменений откройте документ заново в разделе согласования")


def mark_dirty(job):
    # До первой записи на диск. Если сборка прервется, старые файлы не будут выданы как новые.
    job["revision"] += 1
    core.update_job(job["id"], revision=job["revision"])


def stream_digest(file):
    digest = hashlib.sha256()
    for block in iter(lambda: file.read(1024 * 1024), b""):
        digest.update(block)
    return digest.digest()


def _sha256(path):
    with open(path, "rb") as f:
        return stream_digest(f)


def record_integrity(folder, state, files):
    """Обновляем суммы выгрузок только после сборки. Извлеченный текст неизменен до новой проверки."""
    if "dump_sha256" not in state:
        state["dump_sha256"] = _sha256(os.path.join(folder, "dump.json")).hex()
    state["output_sha256"] = {key: _sha256(os.path.join(folder, name)).hex() for key, name in files.items()}


def check_export(file, kind, expected):
    """Проверяем именно те байты, которые попадут в ответ или в архив."""
    if expected is not None:
        if stream_digest(file).hex() != expected:
            raise Conflict("Изменен файл отчета. Пересоберите отчет")
    elif kind in ("docx", "docx_review"):
        # В старых заданиях сравнить байты не с чем. Проверяем структуру и CRC всех частей Word.
        try:
            with zipfile.ZipFile(file) as doc:
                if (not {"[Content_Types].xml", "word/document.xml"}.issubset(doc.namelist())
                        or not doc.getinfo("word/document.xml").file_size or doc.testzip() is not None):
                    raise zipfile.BadZipFile
        except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, zlib.error) as exc:
            raise Conflict("Поврежден файл отчета Word. Пересоберите отчет") from exc


def validate_state(state):
    """Поля, без которых нельзя показать замечания и заново собрать отчет."""
    if not isinstance(state, dict) or not isinstance(state.get("findings"), list):
        raise Conflict("Поврежден state.json задания")
    if not any(key in state for key in ("report_base", "meta", "coverage", "output_sha256", "dump_sha256")):
        return  # старое сокращенное состояние без данных для пересборки
    cov = state.get("coverage", {})
    files = state.get("verify", {}).get("files", {}) if isinstance(state.get("verify"), dict) else None
    if (not isinstance(state.get("meta"), dict) or not state.get("report_base")
            or not isinstance(state.get("pages"), int) or not isinstance(cov, dict)
            or not isinstance(files, dict) or not isinstance(cov.get("found", 0), int)
            or cov.get("found", 0) > len(state["findings"])):
        raise Conflict("Неполные данные отчета в state.json")
    # В старых отчетах пары этих полей еще нет. Если она есть, соглашаться
    # с противоречивым числом прочитанных страниц нельзя даже при 25/25.
    if "checked_pages" in cov or "unread_pages" in cov:
        checked, unread = cov.get("checked_pages"), cov.get("unread_pages")
        if (type(checked) is not int or not isinstance(unread, list)
                or any(type(p) is not int or not 1 <= p <= state["pages"] for p in unread)
                or len(set(unread)) != len(unread) or checked + len(unread) != state["pages"]
                or (unread and cov.get("partial") is not True)):
            raise Conflict("Повреждены данные о прочитанных страницах в state.json")
    hashes = state.get("output_sha256")
    if "output_sha256" in state and (not isinstance(hashes, dict) or set(hashes) != set(files)
                                     or not all(isinstance(v, str) and len(v) == 64 for v in hashes.values())
                                     or not isinstance(state.get("dump_sha256"), str)):
        raise Conflict("Повреждены контрольные суммы отчета в state.json")
    fields = ("clause", "type", "src", "bad", "fix", "good", "note")
    ids = set()
    for f in state["findings"]:
        if (not isinstance(f, dict) or not isinstance(f.get("id"), int) or f["id"] in ids
                or not isinstance(f.get("page"), int) or not 1 <= f["page"] <= state["pages"]
                or f.get("status") not in ("accepted", "rejected", "new")
                or any(not isinstance(f.get(k), str) for k in fields)):
            raise Conflict("Повреждено замечание в state.json")
        ids.add(f["id"])


def load_checked(jid):
    """Получить решения для просмотра и правки без пересборки выгрузок. Вызывать под state_lock."""
    state = core.load_state(jid)
    validate_state(state)
    if not state.get("report_base"):
        raise Conflict("Состояние задания неполное. Повторите проверку документа")
    return state


def dump_requirements(state):
    """Для прежних заданий используем связь выгрузки с цитатами и охватом страниц."""
    if state.get("dump_sha256"):
        return state["dump_sha256"], None, None, None
    coverage = state.get("coverage", {})
    unread = set(coverage["unread_pages"]) if "unread_pages" in coverage else None
    citations = []
    if state.get("verify", {}).get("ok"):
        citations = [(f["page"], f["src"]) for f in run.report_findings(state, state.get("report_options", {}))]
    return None, state["pages"], unread, citations


def check_dump(file, requirements):
    expected, count, unread, citations = requirements
    if expected:
        if stream_digest(file).hex() != expected:
            raise Conflict("Изменен dump.json. Повторите проверку документа")
        return
    try:
        dump = json.load(file)
        pages = dump["lines"]
        if not isinstance(pages, list) or len(pages) != dump["pages_count"] or len(pages) != count:
            raise ValueError
        texts = {}
        for n, page in enumerate(pages, 1):
            if page["pdf_page"] != n or not isinstance(page["lines"], list):
                raise ValueError
            lines = [row["text"] for row in page["lines"]] + page.get("head", []) + page.get("foot", [])
            texts[n] = yo("".join(" ".join(lines).split()))
            if unread is not None and n not in unread and not texts[n]:
                raise ValueError
        if any(yo("".join(src.split())) not in texts[n] for n, src in citations):
            raise ValueError
    except (KeyError, TypeError, ValueError) as exc:
        raise Conflict("Отсутствуют текст или страницы в dump.json. Повторите проверку документа") from exc


def rebuild(job, state, summary=None, *, new_revision=False):
    jid = job["id"]
    if locked(job) or not state or job["status"] != "done":
        raise Conflict("Отчет недоступен для пересборки")
    validate_state(state)
    if summary is not None:
        text = run.clean(yo(summary)).strip()
        if not text:
            state["summary_edited"] = False
        elif text != (state["meta"].get("summary") or "").strip():
            state["meta"]["summary"] = text
            state["summary_edited"] = True
    st = core.load_settings()
    st.update(json.loads(job.get("settings") or "{}"))
    try:
        with open(os.path.join(core.job_dir(jid), "dump.json"), "rb") as file:
            check_dump(file, dump_requirements(state))
        name, checksum = job.get("source_name"), job.get("source_sha256")
        if not name or not checksum:
            # В старой БД нет контрольной суммы при загрузке. Фиксируем доступный
            # оригинал до сборки и сверяем его повторно при последующих операциях.
            path = office.checked_source(core.job_dir(jid), job)
            name = os.path.basename(path)
            checksum = checksum or state.get("source_sha256") or _sha256(path).hex()
        state.update(source_name=name, source_sha256=checksum)
        if new_revision:
            # Прерванная сборка может оставить неполные файлы. Не выдавать их,
            # но сохранить версию решений для повторной попытки из той же вкладки.
            core.update_job(jid, report_revision=-1)
        v = run.build_report(core.job_dir(jid), state, st, lambda m: None)
    except (OSError, RuntimeError) as exc:
        raise Conflict("Пересборка не выполнена. Проверьте исходный файл и журнал задания") from exc
    if not v.get("files", {}).get("docx"):
        raise Conflict(v.get("error") or "Отчет не собран")
    state["verify"] = v
    core.save_state(jid, state)
    revision = job["revision"] + int(new_revision)
    core.update_job(jid, findings=v.get("count", 0), verify_ok=int(bool(v.get("ok"))),
                    verify_score=f"{v.get('passed', 0)}/{v.get('total', 0)}", error=v.get("error") or "",
                    revision=revision, report_revision=revision, source_name=name, source_sha256=checksum)
    return v


def approval_parts(job, state):
    """Одинаковая проверка состояния и выгрузок в рабочей папке и внутри архива."""
    if not job.get("source_sha256") or any(state.get(k) != job.get(k) for k in ("source_name", "source_sha256")):
        raise Conflict("Не удалось подтвердить версию исходного документа. Повторите согласование")
    files = state.get("verify", {}).get("files", {})
    if not files.get("docx"):
        raise Conflict("Отчет не собран")
    digest = hashlib.sha256(json.dumps([job["generation"], job["revision"], state], sort_keys=True).encode())
    return digest, sorted(set(files.values()))


def fingerprint(job, state):
    """Сверяем оригинал с сохраненной в состоянии суммой, связываем решения и файлы отчета."""
    folder = core.job_dir(job["id"])
    try:
        office.checked_source(folder, job)
    except (RuntimeError, OSError) as exc:
        raise Conflict("Исходный документ недоступен или изменен. Проверьте оригинал") from exc
    try:
        digest, files = approval_parts(job, state)
        for fn in files:
            digest.update(_sha256(os.path.join(folder, fn)))
        return digest.hexdigest()
    except OSError as exc:
        raise Conflict("Не все файлы согласованного отчета доступны") from exc


def validate_approval(job, state):
    if dirty(job) or not job.get("wf_digest") or fingerprint(job, state) != job["wf_digest"]:
        raise Conflict("Версия согласованного отчета не подтверждена. Откройте документ заново и повторите согласование")


def current(job):
    state = core.load_state(job["id"])
    if not state or job["status"] != "done":
        raise Conflict("Отчет еще не готов")
    validate_state(state)
    if locked(job):
        validate_approval(job, state)
    elif dirty(job):
        if core.PAUSED.is_set():
            raise Conflict("Восстановление из копии. Скачайте отчет после завершения операции")
        rebuild(job, state)
    return state
