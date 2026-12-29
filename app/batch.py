"""Пакет документов: сравнение версий (п. 3.8) и сверка реквизитов между документами (п. 5.15)."""
import difflib
import hashlib
import itertools
import json
import os
import re

from . import core, reports
from .pipeline.autofix import nearest_address
from .pipeline.common import AUTHOR, norm, yo
from .pipeline.preflight import has_text

PHONE = re.compile(r"\+7[\s(]*\d{3}[\s)]*\d{3}[\s-]?\d{2}[\s-]?\d{2}|\+998[\d\s]{9,13}")
MAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.\w+")
ADDR = re.compile(r"(ул\.|пр-т|пр-кт|проспект|пер\.|ш\.|наб\.|мкр|вл\.|д\.\s*\d)")


def load_dump(jid, *, expected=None):
    p = os.path.join(core.job_dir(jid), "dump.json")
    if not os.path.exists(p):
        return None
    with open(p, "rb") as fh:
        raw = fh.read()
    if expected and hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError(f"Изменен dump.json задания {jid}")
    dump = json.loads(raw)
    if (not isinstance(dump, dict) or not isinstance(dump.get("lines"), list)
            or dump.get("pages_count", len(dump["lines"])) != len(dump["lines"])):
        raise ValueError(f"Неполный список страниц в dump.json задания {jid}")
    for number, page in enumerate(dump["lines"], 1):
        if (not isinstance(page, dict) or page.get("pdf_page") != number
                or not isinstance(page.get("lines"), list)
                or any(not isinstance(row, dict) or not isinstance(row.get("text"), str) for row in page["lines"])
                or any(not isinstance(page.get(k, []), list) or not all(isinstance(s, str) for s in page.get(k, []))
                       for k in ("head", "foot"))):
            raise ValueError(f"Повреждена страница {number} в dump.json задания {jid}")
    return dump


def _page_hash(p):
    text = " ".join(ln["text"] for ln in p["lines"])
    # Одинаковое отсутствие текста у двух фотографий или сканов не доказывает сходство.
    try:
        if not text.strip() or not has_text(dict(p, head=[], foot=[])):
            return None
    except TypeError as exc:
        raise ValueError(f"Повреждены координаты страницы {p['pdf_page']}") from exc
    return hashlib.sha1(text.encode("utf-8", "surrogatepass")).digest()


def _page_text(p):
    return [ln["text"] for ln in p["lines"]] + p.get("head", []) + p.get("foot", [])


def analyze(jobs, st):
    """Документы пакета разбираются по одному: в памяти — отпечатки страниц и найденные реквизиты, а не тексты
    всех документов сразу (пакет до 200 каталогов занимал гигабайты)."""
    compare, requisites = st.get("batch_compare", True), st.get("batch_requisites", True)
    docs = {}                                          # номер → (задание, отпечатки страниц)
    seen = {}
    for j in jobs:
        if j["status"] != "done":
            continue
        d = load_dump(j["id"])
        if not d:
            continue
        k = j["id"]
        docs[k] = (j, [_page_hash(p) for p in d["lines"]] if compare else [])
        if requisites:
            _collect_requisites(k, d, seen)
        del d
    res = {"groups": [], "requisites": []}
    # версии
    if compare:
        threshold = int(st.get("batch_similarity") or 50)
        texts = {k: h for k, (j, h) in docs.items()}
        used = set()
        for a in docs:
            if a in used:
                continue
            g = [a]
            for b in docs:
                if b == a or b in used or not texts[a] or len(texts[a]) != len(texts[b]):
                    continue
                equal = sum(x is not None and x == y for x, y in zip(texts[a], texts[b]))
                if 100 * equal >= threshold * len(texts[a]):
                    g.append(b)
            if len(g) > 1:
                used |= set(g)
                base = (load_dump(a) or {}).get("lines") or []
                diffs = []
                for b in g[1:]:
                    pages = []
                    for pa, pb in zip(base, (load_dump(b) or {}).get("lines") or []):
                        la, lb = _page_text(pa), _page_text(pb)
                        if la != lb:
                            # Только первые две строки — заголовки. "--" и "++" бывают в самом документе.
                            changes = difflib.unified_diff(la, lb, lineterm="", n=0)
                            diff = (s for s in itertools.islice(changes, 2, None) if not s.startswith("@@"))
                            pages.append({"page": pa["pdf_page"], "diff": list(itertools.islice(diff, 40))})
                    diffs.append({"job": b, "name": docs[b][0]["name"], "pages": pages})
                res["groups"].append({"base": a, "base_name": docs[a][0]["name"], "others": diffs})
    # реквизиты
    if requisites:
        for key, per in seen.items():
            if len(per) < 2:
                continue
            for k, addrs in per.items():
                others = {norm(a).lower(): a for kk, aa in per.items() if kk != k for a in aa}
                for a, pg in addrs.items():
                    if norm(a).lower() not in others:
                        alt = sorted(others.values(),
                                     key=lambda x: -difflib.SequenceMatcher(None, x.lower(), a.lower()).ratio())
                        # Привязываем имена к ближайшему варианту, который цитируем в отчете.
                        best = norm(alt[0]).lower()
                        where = sorted({docs[kk][0]["name"] for kk, aa in per.items() if kk != k
                                        and any(norm(address).lower() == best for address in aa)})
                        res["requisites"].append({"job": k, "name": docs[k][0]["name"], "page": pg, "key": key,
                                                  "address": a, "others": alt[:3], "docs": where[:6]})
    return res


def _collect_requisites(k, d, seen):
    for p in d["lines"]:
        lines = [ln["text"].strip() for ln in p["lines"]]
        for i, t in enumerate(lines):
            for m in list(PHONE.finditer(t)) + list(MAIL.finditer(t)):
                key = m.group(0).lower() if m.re is MAIL else re.sub(r"[\s()-]", "", m.group(0))
                addr = nearest_address(lines, i) or ""
                if addr:
                    seen.setdefault(key, {}).setdefault(k, {})[addr] = p["pdf_page"]


def _path(batch):
    if not batch or not re.fullmatch(r"[\w-]+", batch):
        return None
    return os.path.join(core.BATCHES, batch + ".json")


def invalidate(batch):
    path = _path(batch)
    if path:
        try:
            os.unlink(path)
        except FileNotFoundError:
            pass


def _signature(jobs):
    # Повторное извлечение текста меняет сравнение даже при прежнем составе пакета.
    members = []
    for j in jobs:
        try:
            stat = os.stat(os.path.join(core.job_dir(j["id"]), "dump.json"))
            stamp = [stat.st_mtime_ns, stat.st_size, stat.st_ino]
        except OSError:
            stamp = None
        members.append([j["id"], j.get("generation", 0), j["status"], stamp])
    return members


def _calculate(batch, jobs):
    path = _path(batch)
    if not path or len(jobs) < 2 or any(j["status"] not in ("done", "failed") for j in jobs):
        return None
    try:
        res = analyze(jobs, core.load_settings())
    except (OSError, ValueError):
        return None
    res["members"] = _signature(jobs)
    if res["members"] != _signature(core.list_jobs(batch=batch)):
        return None
    core.write_json_atomic(path, res, indent=1)
    if res["members"] != _signature(core.list_jobs(batch=batch)):
        invalidate(batch)
        return None
    return res


def maybe_finish(batch):
    res = _calculate(batch, core.list_jobs(batch=batch))
    if not res:
        return
    # Расхождения реквизитов включаем только в еще редактируемые документы.
    by_job = {}
    seen_addr = set()
    for r in res["requisites"]:
        if (r["job"], r["address"]) in seen_addr:
            continue
        seen_addr.add((r["job"], r["address"]))
        by_job.setdefault(r["job"], []).append(r)
    for jid, items in by_job.items():
        with core.state_lock(jid):
            if res["members"] != _signature(core.list_jobs(batch=batch)):
                return
            job = core.get_job(jid)
            if not job or job["status"] != "done" or reports.locked(job):
                continue
            try:
                state = reports.load_checked(jid)
            except reports.Conflict as exc:
                core.log.warning("Сводка пакета %s, задание %s пропущено: %s", batch, jid, exc)
                continue
            old_count = len(state["findings"])
            have = {norm(f["src"]) for f in state["findings"]}
            for r in items:
                src = yo(r["address"])
                if norm(src) in have:
                    continue
                state["findings"].append({
                    "id": max([f["id"] for f in state["findings"]] + [0]) + 1, "status": "new", "rule": "batch",
                    "page": r["page"], "clause": "контакты", "type": AUTHOR, "src": src, "bad": src, "fix": "—", "good": "—",
                    "note": f"Сверка с другими документами пакета: рядом с «{r['key']}» в документах {', '.join(r['docs'][:3])} "
                            f"указан адрес «{yo(r['others'][0]) if r['others'] else ''}» (п. 5.15)."})
                have.add(norm(src))
            if len(state["findings"]) != old_count:
                reports.mark_dirty(job)
                core.save_state(jid, state)
                reports.rebuild(job, state)


def load(batch):
    path = _path(batch)
    if not path:
        return None
    jobs = core.list_jobs(batch=batch)
    try:
        with open(path, encoding="utf-8") as fh:
            res = json.load(fh)
        if len(jobs) >= 2 and isinstance(res, dict) and res.get("members") == _signature(jobs):
            return res
        invalidate(batch)
    except (OSError, ValueError):
        pass
    return _calculate(batch, jobs)
