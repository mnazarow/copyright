"""Версия решений и соответствующий ей отчет. Запись и выдача выполняются под state_lock."""
import hashlib
import json
import os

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


def _sha256(path):
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.digest()


def rebuild(job, state, summary=None):
    jid = job["id"]
    if locked(job) or not state or job["status"] != "done":
        raise Conflict("Отчет недоступен для пересборки")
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
        name, checksum = job.get("source_name"), job.get("source_sha256")
        if not name or not checksum:
            # В старой БД нет контрольной суммы при загрузке. Фиксируем доступный
            # оригинал до сборки и сверяем его повторно при последующих операциях.
            path = office.checked_source(core.job_dir(jid), job)
            name = os.path.basename(path)
            checksum = checksum or state.get("source_sha256") or _sha256(path).hex()
        state.update(source_name=name, source_sha256=checksum)
        v = run.build_report(core.job_dir(jid), state, st, lambda m: None)
    except (OSError, RuntimeError) as exc:
        raise Conflict("Пересборка не выполнена. Проверьте исходный файл и журнал задания") from exc
    if not v.get("files", {}).get("docx"):
        raise Conflict(v.get("error") or "Отчет не собран")
    state["verify"] = v
    core.save_state(jid, state)
    core.update_job(jid, findings=v.get("count", 0), verify_ok=int(bool(v.get("ok"))),
                    verify_score=f"{v.get('passed', 0)}/{v.get('total', 0)}", error=v.get("error") or "",
                    report_revision=job["revision"], source_name=name, source_sha256=checksum)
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
    if locked(job):
        validate_approval(job, state)
    elif dirty(job):
        if core.PAUSED.is_set():
            raise Conflict("Восстановление из копии. Скачайте отчет после завершения операции")
        rebuild(job, state)
    return state
