"""Веб-сервис «Корректор»: загрузка PDF, отчет о корректорской вычитке, настройки, документация."""
import asyncio
import codecs
import collections
import contextlib
import datetime as dt
import hashlib
import hmac
import http
import io
import json
import os
import re
import secrets
import shutil
import tempfile
import threading
import time
import zipfile
import zlib
from html import escape as html_escape
from typing import Annotated
from urllib.parse import quote, urlsplit

import markdown
from fastapi import FastAPI, File, Form, HTTPException, Request, UploadFile
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
    StreamingResponse,
)
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from markdown.extensions.toc import slugify_unicode
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException as StarletteHTTPException

from . import admin, analytics, core, oidc, reports, totp, users, workflow
from . import batch as batchmod
from .pipeline import office, run
from .pipeline.common import AUTHOR, TYPES, yo
from .settings_schema import DEFAULTS, GROUPS, PROFILES, SCHEMA, S, profile_overrides


@contextlib.asynccontextmanager
async def lifespan(_app):
    if core.load_settings().get("auth_required", True) is not False and not core.ADMIN_PASSWORD.strip():
        raise RuntimeError("Задайте KORREKTOR_ADMIN_PASSWORD для запуска с обязательным входом")
    core.start_workers()
    yield


app = FastAPI(title="Корректор", version=core.VERSION_FULL, docs_url="/api/docs", redoc_url=None, lifespan=lifespan)
app.mount("/static", StaticFiles(directory=os.path.join(core.APP_DIR, "static")), name="static")
DOCS_DIR = os.path.join(core.ROOT, "docs")
app.mount("/docs-files", StaticFiles(directory=DOCS_DIR), name="docs-files")
tpl = Jinja2Templates(directory=os.path.join(core.APP_DIR, "templates"))
def _asset_version():
    """Метка для ссылок на стили и скрипты (?v=…): меняется с любым изменением файлов app/static — после
    обновления браузер не берет старые файлы из кеша, даже если номер версии не менялся."""
    import hashlib
    h = hashlib.sha1(f"{core.VERSION}|{core.BUILD}".encode())
    for dirpath, dirnames, files in os.walk(os.path.join(core.APP_DIR, "static")):
        dirnames.sort()
        for fn in sorted(files):
            try:
                s = os.stat(os.path.join(dirpath, fn))
            except OSError:
                continue
            h.update(f"{os.path.relpath(os.path.join(dirpath, fn), core.APP_DIR)}|{s.st_size}|{s.st_mtime_ns}".encode())
    return h.hexdigest()[:10]


_prompt_label = {"key": None, "value": ""}


def prompt_label():
    """«мастер-промпт v5.7» — по первой строке действующего промпта (своего или встроенного)."""
    try:
        info = run_prompt_info()
        key = (info["path"], os.path.getmtime(info["path"]))
    except (OSError, IndexError):
        return "мастер-промпт"
    if _prompt_label["key"] != key:
        m = re.search(r"\bv\s?(\d+(?:\.\d+)+)", info.get("title") or "", flags=re.IGNORECASE)
        label = f"мастер-промпт v{m.group(1)}" if m else "мастер-промпт"
        if info.get("custom"):
            label += " (свой)"
        _prompt_label.update(key=key, value=label)
    return _prompt_label["value"]


tpl.env.globals.update(version=core.VERSION, version_full=core.VERSION_FULL, build=core.build_label(),
                       asset_v=_asset_version(), prompt_label=prompt_label, TYPES=TYPES, AUTHOR=AUTHOR)

DOC_PAGES = [
    ("index", "Обзор и быстрый старт"),
    ("methodology", "Методология вычитки"),
    ("usage", "Работа с сервисом"),
    ("analytics", "Аналитика отчетов"),
    ("trends", "Тренды"),
    ("users", "Пользователи, роли и журнал"),
    ("integrations", "Уведомления и интеграции"),
    ("standards", "Стандарт оформления и справочник"),
    ("settings", "Справочник настроек"),
    ("installation", "Установка, обновление, удаление"),
    ("administration", "Администрирование и безопасность"),
    ("api", "REST API и интеграция"),
    ("faq", "Вопросы и неполадки"),
]
PUBLIC = ("/login", "/static", "/api/health")


# ------------------------------------------------------------------ ошибки
STATUS_TITLES = {400: "Неверный запрос", 401: "Требуется вход", 403: "Нет доступа", 404: "Не найдено",
                 405: "Действие недоступно", 409: "Действие сейчас невозможно", 413: "Слишком большой файл",
                 422: "Неверные данные", 429: "Слишком много запросов", 500: "Внутренняя ошибка",
                 502: "Сервис недоступен", 503: "Сервис временно недоступен"}
DEFAULT_MSG = {404: "Страница или задание не найдены — возможно, задание удалено или ссылка устарела.",
               405: "Эту страницу нельзя открыть напрямую: действие выполняется кнопкой на странице сервиса.",
               500: "Внутренняя ошибка сервиса — действие не выполнено."}


def _wants_html(request):
    """Ответ об ошибке страницей (браузер) или JSON (REST API, скрипты, запросы fetch)."""
    if request.url.path.startswith("/api/"):
        return False
    return "text/html" in request.headers.get("accept", "")


def _error_page(request, code, msg, eid=""):
    title = STATUS_TITLES.get(code, f"Ошибка {code}")
    try:
        return tpl.TemplateResponse(request, "error.html", ctx(request, "error", title=title, msg=msg, eid=eid, code=code),
                                    status_code=code)
    except Exception:  # noqa — страница ошибки не должна сама падать
        core.log.exception("страница ошибки")
        return HTMLResponse(f"<!doctype html><meta charset='utf-8'><title>{html_escape(title)}</title>"
                            f"<div style='font:16px Arial;margin:40px'><h2>{html_escape(title)}</h2><p>{html_escape(msg)}</p>"
                            + (f"<p>Номер ошибки: {html_escape(eid)}</p>" if eid else "") + "<p><a href='/'>На главную</a></p></div>",
                            status_code=code)


def _deny(request, code, msg):
    """Отказ из промежуточного слоя: страница для браузера, JSON для REST API."""
    if _wants_html(request):
        return _error_page(request, code, msg)
    return JSONResponse({"error": msg}, status_code=code)


def _phrase(code):
    try:
        return http.HTTPStatus(code).phrase
    except ValueError:
        return ""


@app.exception_handler(StarletteHTTPException)
async def http_error(request: Request, exc: StarletteHTTPException):
    code = exc.status_code
    detail = exc.detail if isinstance(exc.detail, str) else ""
    msg = detail if detail and detail != _phrase(code) else DEFAULT_MSG.get(code, STATUS_TITLES.get(code, f"Ошибка {code}"))
    resp = _error_page(request, code, msg) if _wants_html(request) else JSONResponse({"error": msg, "detail": msg},
                                                                                     status_code=code)
    for k, v in (getattr(exc, "headers", None) or {}).items():
        resp.headers[k] = v
    return resp


VALIDATION_WORDS = (("missing", "обязательное поле не заполнено"), ("int", "нужно целое число"),
                    ("float", "нужно число"), ("bool", "нужно «да» или «нет»"), ("json", "неверный JSON"),
                    ("string", "нужна строка"), ("list", "нужен список"), ("dict", "нужен объект"))


@app.exception_handler(RequestValidationError)
async def validation_error(request: Request, exc: RequestValidationError):
    parts = []
    for e in exc.errors()[:6]:
        field = ".".join(str(x) for x in e.get("loc", []) if x not in ("body", "query", "path", "header", "cookie")) or "запрос"
        t = str(e.get("type", ""))
        what = next((w for k, w in VALIDATION_WORDS if k in t), None) or str(e.get("msg", "неверное значение"))
        parts.append(f"«{field}» — {what}")
    msg = "Неверные данные запроса: " + "; ".join(parts)
    if _wants_html(request):
        return _error_page(request, 422, msg)
    return JSONResponse({"error": msg, "detail": jsonable_encoder(exc.errors())}, status_code=422)


@app.exception_handler(Exception)
async def unhandled_error(request: Request, exc: Exception):
    """Необработанная ошибка: номер для поиска в журнале службы, понятная страница или JSON вместо «Internal Server
    Error»."""
    eid = secrets.token_hex(4)
    core.log.error("ошибка %s: %s %s — %s", eid, request.method, request.url.path, exc, exc_info=exc)
    msg = core.explain_error(exc) if isinstance(exc, (MemoryError, OSError)) else DEFAULT_MSG[500]
    if _wants_html(request):
        return _error_page(request, 500, msg, eid)
    return JSONResponse({"error": f"{msg} Номер ошибки: {eid}", "error_id": eid}, status_code=500)
SETUP_2FA_OK = ("/account", "/logout", "/static", "/login")      # пока обязательный второй фактор не подключен


# ------------------------------------------------------------------ доступ
def authed(request: Request):
    """→ (пользователь, способ): способ 'cookie' — браузер, 'token' — токен REST API (только /api/…), 'open' — вход отключен."""
    st = core.load_settings()
    if st.get("auth_required") is False:
        return users.get(users.BUILTIN), "open"
    if not core.ADMIN_PASSWORD.strip():
        return None, None
    tok = core.check_token(request.cookies.get("korrektor", ""))
    if tok:
        u = users.get(tok[0])
        if u and u.get("active") and hmac.compare_digest(tok[1].encode(), users.session_stamp(u).encode()):
            return u, "cookie"
    tok = st.get("api_token")
    auth = request.headers.get("authorization", "")
    if tok and request.url.path.startswith("/api/") and hmac.compare_digest(auth.encode(), f"Bearer {tok}".encode()):
        return {"id": -1, "login": "api", "name": "REST API", "role": "corrector", "source": "token", "active": 1,
                "email": "", "department": ""}, "token"
    return None, None


def same_origin(request: Request):
    """Защита от межсайтовых запросов: POST из браузера должен прийти со страницы этого же сервиса."""
    src = request.headers.get("origin") or request.headers.get("referer")
    if not src:
        return True                                   # не браузер (curl, скрипт) — браузеры всегда шлют Origin
    host = request.headers.get("x-forwarded-host") or request.headers.get("host", "")
    return urlsplit(src).netloc == host


@app.middleware("http")
async def guard(request: Request, call_next):
    path = request.url.path
    request.state.user = None
    st_ = core.load_settings()
    if path != "/api/health" and (st_.get("allowed_networks") or st_.get("admin_networks")):
        ip = users.client_ip(request)
        if not users.ip_allowed(ip, st_.get("allowed_networks")) or (
                path.startswith(users.ADMIN_PATHS) and not users.ip_allowed(ip, st_.get("admin_networks"))):
            core.log.warning("доступ запрещен: %s %s", ip, path)
            msg = f"Доступ с адреса {ip} запрещен настройками сервиса (разрешенные сети). Обратитесь к администратору."
            if path.startswith("/api/"):
                return JSONResponse({"error": msg}, status_code=403)
            return HTMLResponse(f"<!doctype html><meta charset='utf-8'><title>Доступ запрещен</title>"
                                f"<p style='font:16px Arial;margin:40px'>{html_escape(msg)}</p>", status_code=403)
    if core.RESTORING.is_set() and path != "/api/health" and not path.startswith("/static"):
        return _deny(request, 503, "Идет восстановление из резервной копии — обновите страницу через минуту.")
    if path.startswith(PUBLIC) or path == "/metrics":
        return await call_next(request)
    user, how = authed(request)
    if not user:
        if path.startswith("/api/"):
            return JSONResponse({"error": "требуется авторизация"}, status_code=401)
        return RedirectResponse("/login?next=" + quote(path), status_code=303)
    request.state.user = user
    if how == "cookie" and not path.startswith(SETUP_2FA_OK) and totp.required(user, core.load_settings()) \
            and not totp.enabled(user["login"]):
        # обязательный второй фактор включили, когда сеанс уже был открыт: сначала подключить
        if path.startswith("/api/") or request.method != "GET":
            return JSONResponse({"error": "подключите двухфакторный вход в профиле"}, status_code=403)
        return RedirectResponse("/account/2fa?required=1", status_code=303)
    if core.PAUSED.is_set() and request.method not in ("GET", "HEAD", "OPTIONS"):
        return _deny(request, 503, "Идет восстановление из резервной копии — повторите через минуту.")
    if request.method not in ("GET", "HEAD", "OPTIONS") and how != "token" and not same_origin(request):
        return _deny(request, 403, "Запрос с чужой страницы отклонен (защита от межсайтовых запросов). Откройте сервис "
                                   "по его адресу и повторите действие.")
    # номера заданий — только в каноническом виде (FastAPI принял бы и «+1», «1.0», « 1» — обход проверок)
    m = users.JOB_PATH.match(path)
    ids = [m.group(1)] if m else []
    bad_id = False
    if path.startswith(("/compare", "/api/compare")):
        vals = [(k, v) for k, v in request.query_params.multi_items() if k in ("a", "b", "job", "p")]
        bad_id = any(not users.ID_RE.fullmatch(v) for _, v in vals)
        ids = [v for k, v in vals if k != "p"]
    if bad_id or any(not users.ID_RE.fullmatch(i) for i in ids):
        return _deny(request, 404, "Неверный номер задания.")
    if ids and users.own_only(user) is not None and not all(users.job_visible(user, int(i)) for i in ids):
        if path.startswith("/api/"):
            return JSONResponse({"error": "задание не найдено"}, status_code=404)
        return HTMLResponse(tpl.get_template("denied.html").render(ctx(request, "denied", msg="Это задание загрузил другой сотрудник")),
                            status_code=404)
    if not users.path_allowed(user, request.method, path):
        msg = f"Недостаточно прав: роль «{users.ROLES.get(user['role'], user['role'])}»"
        if path.startswith("/api/") or request.method != "GET":
            return JSONResponse({"error": msg}, status_code=403)
        return HTMLResponse(tpl.get_template("denied.html").render(ctx(request, "denied", msg=msg)), status_code=403)
    return await call_next(request)


class _DataAccess:
    """Отслеживаем запрос до конца ответа, в том числе скачивание с ленивой пересборкой."""
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (scope["type"] != "http" or path == "/api/health" or path.startswith("/static/") or
                (scope["method"] == "POST" and re.fullmatch(r"/settings/backups/[^/]+/restore", path))):
            return await self.app(scope, receive, send)
        with core.service_activity() as admitted:
            if not admitted:
                response = JSONResponse({"error": "Идет восстановление из копии. Обновите страницу позже."},
                                        status_code=503)
                return await response(scope, receive, send)
            return await self.app(scope, receive, send)


app.add_middleware(_DataAccess)


def safe_next(nxt):
    """Только относительный адрес внутри сервиса (защита от открытого перенаправления)."""
    nxt = (nxt or "/").strip()
    if not nxt.startswith("/") or nxt.startswith(("//", "/\\")) or any(ord(ch) < 32 or ch == "\x7f" for ch in nxt):
        return "/"
    return nxt


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, next: str = "/", error: str = ""):
    st = core.load_settings()
    return tpl.TemplateResponse(request, "login.html", {"next": next, "error": error, "page": "login",
                                                        "ldap": st.get("ldap_enabled"),
                                                        "oidc": oidc.enabled(st) and (st.get("oidc_button") or "Единый вход"),
                                                        "cert": bool(st.get("cert_login_enabled"))})


_fails = {}                                           # ключ → [попыток, время блокировки]
_fails_lock = __import__("threading").Lock()


def _take_attempt(keys_limits):
    """Атомарно занимает попытку входа для всех ключей до проверки пароля или кода: параллельные запросы
    не обходят ограничение. → False, если хотя бы один ключ заблокирован."""
    now = time.time()
    with _fails_lock:
        if len(_fails) > 20000:                        # чистим только истекшие записи
            for k in [k for k, v in _fails.items() if v[1] and v[1] < now]:   # действующие блокировки сохраняются
                _fails.pop(k, None)
        if len(_fails) > 50000:                        # поток незаблокированных записей — память не растет без предела
            for k in list(_fails)[:25000]:
                if not _fails[k][1]:
                    _fails.pop(k, None)
        for k, lim in keys_limits:
            cnt, until = _fails.get(k, [0, 0])
            if until and until <= now:
                _fails[k] = [0, 0]
            elif until > now or cnt >= lim:
                return False
        for k, lim in keys_limits:
            cnt = _fails.get(k, [0, 0])[0] + 1
            _fails[k] = [cnt, now + 300 if cnt >= lim else 0]
        return True


def _attempt_ok(key, ip=None):
    """Успешный вход: счетчик логина сбрасывается, а занятая попытка адреса возвращается."""
    with _fails_lock:
        _fails.pop(key, None)
        if ip and ip in _fails and not _fails[ip][1]:
            _fails[ip][0] = max(0, _fails[ip][0] - 1)


def _attempts(key):
    return _fails.get(key, [0, 0])[0]


@app.post("/login")
async def login(request: Request, password: str = Form(""), next: str = Form("/"), login: str = Form("")):
    if not same_origin(request):                       # вход с чужой страницы (подмена учетной записи) — отклоняется
        return RedirectResponse("/login?error=1", status_code=303)
    ip = users.client_ip(request) or "?"
    key = f"{ip}|{(login or 'admin').strip().lower()[:64]}"
    # 5 ошибок подряд для логина — пауза 5 минут; 30 ошибок с адреса — пауза для адреса
    if not _take_attempt([(key, 5), (ip, 30)]):
        return RedirectResponse("/login?error=locked&next=" + quote(safe_next(next)), status_code=303)
    st = core.load_settings()
    user, why = await run_in_threadpool(users.authenticate, login, password, st)
    if not user:
        request.state.user = {"login": (login or "admin")[:64]}
        users.audit(request, "login_failed", login or "admin", why or "")
        await asyncio.sleep(1)
        err = "locked" if _attempts(key) >= 5 else ("ldap" if why == "ldap" else "disabled" if why == "disabled" else "1")
        return RedirectResponse("/login?error=" + err + "&next=" + quote(safe_next(next)), status_code=303)
    _attempt_ok(key, ip)
    if totp.enabled(user["login"]) or totp.required(user, st):
        # второй шаг: код из приложения. Промежуточный пропуск подписан с другой «солью» — сеансом он не является
        r = RedirectResponse(("/login/2fa" if totp.enabled(user["login"]) else "/login/2fa-setup")
                             + "?next=" + quote(safe_next(next)), status_code=303)
        r.set_cookie("korrektor_2fa", core.make_token(user["login"], ttl=600, stamp="2fa:" + users.session_stamp(user)),
                     httponly=True, samesite="lax", max_age=600, secure=_https(request))
        return r
    return _start_session(request, user, st, next)


def _https(request):
    return request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https"


def _start_session(request, user, st, nxt, detail="", resp=None):
    users.touch(user["login"])
    request.state.user = user
    users.audit(request, "login", user["login"], detail)
    hours = int(st.get("session_hours") or 336)
    r = resp or RedirectResponse(safe_next(nxt), status_code=303)
    r.set_cookie("korrektor", core.make_token(user["login"], ttl=hours * 3600, stamp=users.session_stamp(user)),
                 httponly=True, samesite="lax", max_age=hours * 3600, secure=_https(request))
    r.delete_cookie("korrektor_2fa")
    r.delete_cookie("korrektor_2fa_new")
    return r


def _pending(request):
    """Пользователь, прошедший первый шаг входа (пароль), или None."""
    tok = core.check_token(request.cookies.get("korrektor_2fa", ""))
    if not tok:
        return None
    u = users.get(tok[0])
    if not u or not u.get("active") or not hmac.compare_digest(tok[1].encode(), ("2fa:" + users.session_stamp(u)).encode()):
        return None
    return u


def _tpl2fa(request, **kw):
    return tpl.TemplateResponse(request, "login2fa.html", {"page": "login", **kw})


@app.get("/login/2fa", response_class=HTMLResponse)
def login_2fa_page(request: Request, next: str = "/", error: str = ""):
    u = _pending(request)
    if not u:
        return RedirectResponse("/login?error=expired", status_code=303)
    return _tpl2fa(request, mode="code", next=safe_next(next), error=error, login=u["login"])


@app.post("/login/2fa")
async def login_2fa(request: Request, code: str = Form(""), next: str = Form("/")):
    if not same_origin(request):
        return RedirectResponse("/login?error=expired", status_code=303)
    u = _pending(request)
    if not u:
        return RedirectResponse("/login?error=expired", status_code=303)
    key = "2fa|" + u["login"].lower()
    if not _take_attempt([(key, 5)]):                  # 5 неверных кодов — пауза 5 минут (атомарно, до проверки)
        r = RedirectResponse("/login?error=locked", status_code=303)
        r.delete_cookie("korrektor_2fa")
        return r
    how = await run_in_threadpool(totp.verify, u["login"], code)
    if not how:
        request.state.user = {"login": u["login"]}
        users.audit(request, "login_failed", u["login"], "неверный код второго фактора")
        await asyncio.sleep(1)
        if _attempts(key) >= 5:
            r = RedirectResponse("/login?error=locked", status_code=303)
            r.delete_cookie("korrektor_2fa")
            return r
        return RedirectResponse("/login/2fa?error=1&next=" + quote(safe_next(next)), status_code=303)
    _attempt_ok(key)
    left = len((totp.get(u["login"]) or {}).get("recovery") or [])
    detail = "двухфакторный вход" if how == "totp" else f"резервный код (осталось {left})"
    return _start_session(request, u, core.load_settings(), next, detail)


@app.get("/login/2fa-setup", response_class=HTMLResponse)
def login_2fa_setup_page(request: Request, next: str = "/", error: str = ""):
    """Обязательное подключение второго фактора при входе (настройка «Двухфакторный вход обязателен для»)."""
    u = _pending(request)
    if not u or totp.enabled(u["login"]):
        return RedirectResponse("/login?error=expired", status_code=303)
    new = oidc._unsign(request.cookies.get("korrektor_2fa_new", "")) or {}
    secret = new.get("s") if new.get("u") == u["login"] and new.get("t") == "totp" else None
    fresh = not secret
    secret = secret or totp.new_secret()
    resp = _tpl2fa(request, mode="setup", next=safe_next(next), error=error, login=u["login"], secret=secret,
                   action="/login/2fa-setup", uri=totp.uri(secret, u["login"]))
    if fresh:
        resp.set_cookie("korrektor_2fa_new", oidc._sign({"t": "totp", "s": secret, "u": u["login"], "exp": time.time() + 600}),
                        httponly=True, samesite="lax", max_age=600, secure=_https(request))
    return resp


@app.post("/login/2fa-setup")
async def login_2fa_setup(request: Request, code: str = Form(""), next: str = Form("/")):
    u = _pending(request)
    if not u or totp.enabled(u["login"]):
        return RedirectResponse("/login?error=expired", status_code=303)
    new = oidc._unsign(request.cookies.get("korrektor_2fa_new", "")) or {}
    if new.get("u") != u["login"] or not new.get("s") or new.get("t") != "totp":
        return RedirectResponse("/login/2fa-setup?next=" + quote(safe_next(next)), status_code=303)
    step = totp.check_code(new["s"], code)
    if not step:
        await asyncio.sleep(1)
        return RedirectResponse("/login/2fa-setup?error=1&next=" + quote(safe_next(next)), status_code=303)
    codes = totp.enable(u["login"], new["s"], step)
    u = users.get(u["login"])                          # отпечаток сеанса изменился вместе со вторым фактором
    request.state.user = u
    users.audit(request, "totp", u["login"], "подключен при входе")
    page = _tpl2fa(request, mode="codes", codes=codes, next=safe_next(next), login=u["login"])
    return _start_session(request, u, core.load_settings(), next, "двухфакторный вход подключен", resp=page)


@app.get("/login/cert")
async def login_cert(request: Request, next: str = "/"):
    """Вход по сертификату (смарт-карте): сертификат проверяет nginx, см. docs/users.md, раздел «Вход по сертификату»."""
    from . import certlogin
    st = core.load_settings()
    if not st.get("cert_login_enabled"):
        raise HTTPException(404)
    u, why = await run_in_threadpool(certlogin.identify, request, st)
    if not u:
        request.state.user = {"login": "сертификат"}
        users.audit(request, "login_failed", "сертификат", why)
        return RedirectResponse("/login?error=cert&next=" + quote(safe_next(next)), status_code=303)
    if totp.enabled(u["login"]) and not st.get("cert_counts_as_2fa", True):
        r = RedirectResponse("/login/2fa?next=" + quote(safe_next(next)), status_code=303)
        r.set_cookie("korrektor_2fa", core.make_token(u["login"], ttl=600, stamp="2fa:" + users.session_stamp(u)),
                     httponly=True, samesite="lax", max_age=600, secure=_https(request))
        return r
    return _start_session(request, u, st, next, "сертификат")


@app.get("/login/oidc")
async def login_oidc(request: Request, next: str = "/"):
    st = core.load_settings()
    if not oidc.enabled(st):
        raise HTTPException(404)
    try:
        url, cookie = await run_in_threadpool(oidc.start, st, request, safe_next(next))
    except Exception as e:  # noqa
        core.log.warning("OIDC: %s", e)
        return RedirectResponse("/login?error=oidc", status_code=303)
    r = RedirectResponse(url, status_code=303)
    r.set_cookie("korrektor_oidc", cookie, httponly=True, samesite="lax", max_age=600,
                 secure=request.url.scheme == "https" or request.headers.get("x-forwarded-proto") == "https")
    return r


@app.get("/login/oidc/callback")
async def login_oidc_callback(request: Request, code: str = "", state: str = "", error: str = "",
                              error_description: str = ""):
    st = core.load_settings()
    if not oidc.enabled(st):
        raise HTTPException(404)
    if error or not code:
        users.audit(request, "login_failed", "oidc", (error + " " + error_description)[:300])
        return RedirectResponse("/login?error=oidc", status_code=303)
    try:
        user, nxt = await run_in_threadpool(oidc.finish, st, request, code, state, request.cookies.get("korrektor_oidc"))
    except Exception as e:  # noqa
        core.log.warning("OIDC: %s", e)
        users.audit(request, "login_failed", "oidc", str(e)[:300])
        return RedirectResponse("/login?error=oidc", status_code=303)
    r = _start_session(request, user, st, nxt, "OpenID Connect")
    r.delete_cookie("korrektor_oidc")
    return r


@app.get("/logout")
def logout(request: Request):
    users.audit(request, "logout")
    r = RedirectResponse("/login", status_code=303)
    r.delete_cookie("korrektor")
    return r


# ------------------------------------------------------------------ страницы
def ctx(request, page, **kw):
    st = core.load_settings()
    user = getattr(request.state, "user", None)
    kw.update(request=request, page=page, st=st, user=user, ROLES=users.ROLES,
              can=lambda a: users.can(user, a),
              auth_on=st.get("auth_required") is not False,
              ai_on=st.get("ai_provider") not in (None, "", "none"))
    return kw


@app.get("/", response_class=HTMLResponse)
def index(request: Request):
    own = users.own_only(request.state.user)
    jobs = core.list_jobs(6, owner=own)
    authors = []
    for j in core.list_jobs(2000, owner=own):
        if j.get("author") and j["author"] not in authors:
            authors.append(j["author"])
    authors = authors[:50]
    return tpl.TemplateResponse(request, "index.html", ctx(request, "index", jobs=jobs, authors=authors,
                                                           profiles=SCHEMA["profile"]["options"],
                                                           modes=SCHEMA["mode"]["options"]))


@app.post("/upload")
async def upload(request: Request, files: Annotated[list[UploadFile], File()], profile: str = Form(""),
                 mode: str = Form(""), note: str = Form(""), author: str = Form(""), department: str = Form(""),
                 doc_type: str = Form("")):
    jobs = await _create_jobs(request, files, profile, mode, note, author, department, doc_type)
    if not jobs:
        raise HTTPException(400, "Не найдено ни одного PDF или документа Word")
    if len(jobs) == 1:
        return RedirectResponse(f"/job/{jobs[0]}", status_code=303)
    return RedirectResponse(f"/batch/{core.get_job(jobs[0])['batch']}", status_code=303)


async def _create_jobs(request, files, profile="", mode="", note="", author="", department="", doc_type=""):
    st = core.load_settings()
    user = getattr(request.state, "user", None) or {}
    author = (author or "").strip()[:120] or (user.get("name") or "" if user.get("role") == "author" else "")
    department = (department or "").strip()[:120] or (user.get("department") or "")
    if st.get("upload_author_required") and not author:
        raise HTTPException(400, "Укажите автора документа (настройка «Требовать автора документа при загрузке»)")
    limit = int(st.get("max_upload_mb") or 200) * 1024 * 1024
    over = {}
    if profile and profile in PROFILES:
        over.update(profile_overrides(profile))
        over = {k: v for k, v in over.items() if v != st.get(k)}
    if mode:
        over["mode"] = mode
    if note:
        over["report_extra_header"] = (st.get("report_extra_header") or "") + "\n" + note
    if st.get("department_scope") and user.get("role") != "admin" and user.get("source") != "token":
        department = (users.get(user.get("login", "")) or user).get("department") or ""   # документ — в отдел загрузившего
    meta = {"owner": user.get("login", ""), "author": author, "department": department,
            "doc_type": (doc_type or "").strip()[:80]}
    bid = core.new_batch_id()
    ids = []
    total = 0
    if len(files) > 200:
        raise HTTPException(413, "За одну загрузку — не больше 200 файлов")
    budget = {"bytes": limit * 3, "jobs": 200}             # на весь запрос, включая содержимое архивов
    try:
        for f in files:
            name = os.path.basename(f.filename or "document.pdf")
            if f.size is not None and f.size > limit:      # отказ до чтения файла в память
                raise HTTPException(413, f"Файл {name} больше {st.get('max_upload_mb')} МБ")
            data = await f.read(limit + 1)
            if len(data) > limit:
                raise HTTPException(413, f"Файл {name} больше {st.get('max_upload_mb')} МБ")
            total += len(data)
            if total > limit * 3:
                raise HTTPException(413, f"За одну загрузку — не больше {limit * 3 // 2**20} МБ")
            ids += await run_in_threadpool(_store_upload, bid, name, data, over, limit, meta,
                                           bool(st.get("office_convert", True)), budget, ids)
    except BaseException:
        for jid in ids:                                    # загрузка прервана — уже созданные задания убираются
            try:
                core.delete_job(jid)
            except Exception:  # noqa
                pass
        raise
    for jid in ids:
        src = office.find_source(core.job_dir(jid)) or ""
        core.update_job(jid, status="queued", step="В очереди" if not src or src.endswith(".pdf")
                        else "В очереди (будет преобразован в PDF)")
    if ids:
        users.audit(request, "upload", ", ".join(map(str, ids)), {"files": len(files), "author": author,
                                                                   "department": department, "type": doc_type})
    core.kick()
    return ids


def _store_upload(bid, name, data, over, limit, meta=None, office_ok=True, budget=None, created=None):
    """Сохраняет PDF (или документ Word/ODT/RTF, а также файлы из ZIP) как задания. Выполняется в пуле потоков.
    budget — общий на запрос остаток распакованных байт и заданий; created — список, куда сразу пишутся номера
    (для отката при ошибке на середине)."""
    ids = created if created is not None else []
    start = len(ids)
    meta = meta or {}
    budget = budget if budget is not None else {"bytes": limit * 3, "jobs": 200}

    def add(fname, blob, ext="pdf"):
        budget["bytes"] -= len(blob)
        budget["jobs"] -= 1
        if budget["bytes"] < 0 or budget["jobs"] < 0:
            raise HTTPException(413, f"За одну загрузку — не больше {limit * 3 // 2**20} МБ после распаковки и "
                                     "не больше 200 документов")
        stem = re.sub(r"\.(pdf|docx?|odt|rtf)$", "", fname, flags=re.IGNORECASE)
        source_name = "source." + ext
        jid = core.create_job(bid, stem, fname, len(blob), over, source_name=source_name,
                              source_sha256=hashlib.sha256(blob).hexdigest(), **meta)
        d = core.job_dir(jid)
        try:
            os.makedirs(d, exist_ok=False)
        except OSError as exc:
            # Чужой каталог нельзя включать в откат этой загрузки.
            with core.db() as c:
                c.execute("DELETE FROM jobs WHERE id=? AND status='uploading'", (jid,))
            if isinstance(exc, FileExistsError):
                raise HTTPException(409, "Каталог задания уже существует. Проверьте хранилище") from exc
            raise
        ids.append(jid)
        with open(os.path.join(d, source_name), "xb") as fh:
            fh.write(blob)
        # в очередь задание ставится, когда принят весь запрос (_create_jobs): откат не заденет начатую проверку

    def take(fname, blob):
        if blob[:5] == b"%PDF-":
            add(fname, blob)
        elif office_ok and office.is_office(fname, blob):
            add(fname, blob, os.path.splitext(fname.lower())[1][1:])

    def unpack():
        if not name.lower().endswith(".zip"):
            take(name, data)
            return
        try:
            z = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise HTTPException(400, f"Файл {name} — поврежденный ZIP-архив")
        with z:
            docs = [zi for zi in z.infolist() if not zi.is_dir() and not os.path.basename(zi.filename).startswith(("~$", "."))
                    and (zi.filename.lower().endswith(".pdf") or (office_ok and office.is_office(zi.filename)))]
            if sum(zi.file_size for zi in docs) > limit * 3 or len(docs) > 200:      # защита от «zip-бомб»
                raise HTTPException(413, f"Архив {name}: после распаковки больше {limit * 3 // 2**20} МБ "
                                         "или больше 200 файлов")
            for zi in docs:
                try:
                    blob = z.read(zi)
                except (zipfile.BadZipFile, zlib.error, RuntimeError):
                    raise HTTPException(400, f"Архив {name} поврежден или зашифрован ({zi.filename})")
                take(os.path.basename(zi.filename), blob)
    try:
        unpack()
    except BaseException:
        if created is None:
            for jid in ids:
                core.delete_job(jid)
        raise
    return ids[start:] if created is None else []


@app.get("/jobs", response_class=HTMLResponse)
def jobs_page(request: Request):
    return tpl.TemplateResponse(request, "jobs.html", ctx(request, "jobs", jobs=core.list_jobs(owner=users.own_only(request.state.user))))


@app.get("/batch/{bid}", response_class=HTMLResponse)
def batch_page(request: Request, bid: str):
    jobs = core.list_jobs(batch=bid, owner=users.own_only(request.state.user))
    if not jobs:
        raise HTTPException(404)
    return tpl.TemplateResponse(request, "batch.html", ctx(request, "jobs", bid=bid, jobs=jobs, res=batchmod.load(bid)))


@app.get("/job/{jid}", response_class=HTMLResponse)
def job_page(request: Request, jid: int, wf_error: str = ""):
    # Вкладка должна получить ту версию, к которой относятся показанные решения.
    state, problem = None, ""
    with core.state_lock(jid):
        job = core.get_job(jid)
        if not job:
            raise HTTPException(404)
        if job["status"] == "done":
            try:
                state = reports.load_checked(jid)
            except reports.Conflict as exc:
                problem = str(exc)
    lg = read_log(jid, -1)                             # хвост журнала; дальше страница дочитывает новые строки сама
    bsize = len(core.list_jobs(batch=job["batch"])) if job.get("batch") else 1
    wf = None
    if workflow.enabled() and state:
        d = workflow.due(job)
        wf = {"state": job.get("wf_state") or "", "label": workflow.STATES.get(job.get("wf_state") or "", ""),
              "actions": [(a, workflow.LABELS[a], workflow.ACTIONS[a][3]) for a in workflow.allowed(request.state.user, job)],
              "history": workflow.history(jid), "due": d.strftime("%d.%m.%Y") if d else "", "overdue": workflow.overdue(job),
              "blockers": workflow.blockers(job, state=state), "error": wf_error[:300], "names": workflow.STATES,
              "alabels": dict(workflow.LABELS, reset="перепроверка — согласование заново")}
    ai_gap = ""
    if state and state.get("ai"):
        from .pipeline import llm
        ai_gap = llm.not_checked(state["ai"])
    job["generation"] = core.edit_generation(job)
    return tpl.TemplateResponse(request, "job.html", ctx(request, "jobs", job=job, state=state, log=lg["text"],
                                                         log_offset=lg["offset"], log_cut=lg["truncated"], bsize=bsize,
                                                         wf=wf, ai_gap=ai_gap, can_stop=_may_manage(request, job),
                                                         job_problem=problem), status_code=409 if problem else 200)


LOG_CHUNK = 256 * 1024


def read_log(jid, offset=0, limit=LOG_CHUNK):
    """Кусок журнала задания с позиции offset (байты) до последнего целого перевода строки. offset = -1 — хвост
    журнала (последние limit байт). → {"text", "offset", "size", "reset", "truncated"}."""
    p = os.path.join(core.job_dir(jid), "job.log")
    try:
        size = os.path.getsize(p)
    except OSError:
        return {"text": "", "offset": 0, "size": 0, "reset": offset > 0, "truncated": False}
    reset = truncated = False
    if offset == -1:
        offset = max(0, size - limit)
        truncated = offset > 0
    elif offset < 0 or offset > size:
        offset, reset = 0, True                       # журнал начат заново (задание проверяется повторно)
    with open(p, "rb") as fh:
        fh.seek(offset)
        data = fh.read(limit)
    if truncated:                                     # начали с середины строки — до ближайшего перевода строки
        nl = data.find(b"\n")
        data, offset = (data[nl + 1:], offset + nl + 1) if nl >= 0 else (b"", offset)
    if not data.endswith(b"\n"):
        nl = data.rfind(b"\n")
        if nl >= 0:
            data = data[:nl + 1]
        elif len(data) < limit:
            data = b""                                # строка еще пишется — дочитаем в следующий раз
        else:
            # Сверхдлинная строка. Не отдавать часть многобайтной буквы на границе порций.
            _, consumed = codecs.utf_8_decode(data, "replace", False)
            data = data[:consumed or len(data)]
    return {"text": data.decode("utf-8", "replace"), "offset": offset + len(data), "size": size, "reset": reset,
            "truncated": truncated}


def _may_manage(request, job):
    """Останавливать, перезапускать и удалять задание может корректор, администратор или тот, кто его загрузил."""
    user = getattr(request.state, "user", None) or {}
    return users.can(user, "review") or (job.get("owner") and job.get("owner") == user.get("login"))


@app.get("/api/jobs/{jid}/log")
def api_job_log(jid: int, offset: int = 0):
    """Журнал обработки в реальном времени: новые строки с позиции offset, состояние и признаки работы задания."""
    job = core.get_job(jid)
    if not job:
        raise HTTPException(404, "Задание не найдено")
    lg = read_log(jid, offset)
    beat = float(job.get("beat") or 0)
    lg.update(status=job["status"], progress=job["progress"], step=job["step"], error=job.get("error") or "",
              idle=round(time.time() - beat, 1) if beat and job["status"] == "running" else None,
              stopping=jid in core.CANCEL)
    return lg


@app.get("/job/{jid}/log.txt")
@app.get("/api/jobs/{jid}/log.txt")
def job_log_file(jid: int):
    job = core.get_job(jid)
    p = os.path.join(core.job_dir(jid), "job.log")
    if not job or not os.path.exists(p):
        raise HTTPException(404, "Журнала задания нет")
    return FileResponse(p, media_type="text/plain; charset=utf-8", filename=f"journal_{jid}.txt")


def _check_action(job, generation):
    # Старые клиенты могли не передавать номер проверки. После восстановления он обязателен.
    if (generation is not None or job.get("restore_base")) and generation != core.edit_generation(job):
        raise HTTPException(409, "После открытия страницы проверка изменилась. Обновите страницу")


def _cancel(request, jid, generation):
    with core.state_lock(jid):
        job = core.get_job(jid)
        if not job:
            raise HTTPException(404, "Задание не найдено")
        if not _may_manage(request, job):
            raise HTTPException(403, "Остановить задание может корректор, администратор или тот, кто его загрузил")
        _check_action(job, generation)
        res = core.cancel_job(jid)
    if res:
        users.audit(request, "job_cancel", jid, job["name"] + (" (из очереди)" if res == "stopped" else ""))
    return res


@app.post("/job/{jid}/cancel")
def job_cancel(request: Request, jid: int, generation: int | None = Form(None)):
    _cancel(request, jid, generation)
    return RedirectResponse(f"/job/{jid}", status_code=303)


@app.post("/api/jobs/{jid}/cancel")
def api_job_cancel(request: Request, jid: int, generation: int | None = None):
    """Остановка задания: {"ok": true, "result": "stopped" (снято из очереди) | "stopping" (останавливается)}."""
    res = _cancel(request, jid, generation)
    if not res:
        return JSONResponse({"ok": False, "error": "задание уже завершено"}, status_code=409)
    return {"ok": True, "result": res}


@app.post("/job/{jid}/workflow")
async def job_workflow(request: Request, jid: int, action: str = Form(...), comment: str = Form(""),
                       generation: int = Form(0), revision: int | None = Form(None)):
    try:
        await run_in_threadpool(workflow.act, request, jid, action, comment, generation, revision)
    except ValueError as e:
        return RedirectResponse(f"/job/{jid}?wf_error={quote(str(e))}#workflow", status_code=303)
    return RedirectResponse(f"/job/{jid}#workflow", status_code=303)


@app.post("/api/jobs/{jid}/workflow")
async def api_job_workflow(request: Request, jid: int):
    """Согласование через REST API: {"action": "take|return|approve|sign|fixed|reopen", "comment": "…"}."""
    body = await json_body(request, {})
    try:
        state = await run_in_threadpool(workflow.act, request, jid, str(body.get("action", "")), str(body.get("comment", "")),
                                        body.get("generation"), body.get("revision"))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=409)
    return {"ok": True, "state": state, "label": workflow.STATES[state]}


@app.exception_handler(reports.Conflict)
async def report_conflict(request, exc):
    return JSONResponse({"ok": False, "error": str(exc)}, status_code=409)


def _source(job):
    try:
        return office.checked_source(core.job_dir(job["id"]), job)
    except (RuntimeError, OSError) as exc:
        raise HTTPException(409, str(exc)) from exc


@app.get("/job/{jid}/file/{kind}")
def job_file(jid: int, kind: str):
    with core.state_lock(jid):
        return _job_file(jid, kind)


@contextlib.contextmanager
def _export_snapshot(path, kind, state):
    """И в отдельном ответе, и в ZIP выдаем проверенный снимок, а не повторно открытый файл."""
    with tempfile.SpooledTemporaryFile(max_size=2**20) as snap:
        try:
            with open(path, "rb") as fh:
                shutil.copyfileobj(fh, snap, length=2**20)
        except FileNotFoundError as exc:
            raise HTTPException(404, "Файл отчета не найден на сервере — нажмите «Пересобрать отчет» или проверьте документ заново") from exc
        size = snap.tell()
        snap.seek(0)
        reports.check_export(snap, kind, state.get("output_sha256", {}).get(kind))
        snap.seek(0)
        yield snap, size


def _job_file(jid, kind):
    job = core.get_job(jid)
    if not job:
        raise HTTPException(404)
    if kind == "source":
        return FileResponse(_source(job), filename=job["filename"])
    if job["status"] != "done":
        raise HTTPException(404, "Отчет еще не готов")
    state = reports.current(job)
    st = core.load_settings()
    v = state.get("verify", {})
    fn = v.get("files", {}).get(kind)
    if kind == "docx" and not v.get("ok") and not st.get("report_allow_unverified"):
        raise HTTPException(403, "Отчет не прошел машинную проверку (п. 0.9). Скачивание непринятого отчета "
                                 "можно разрешить в настройках: «Отчет» → «Разрешать скачивание непринятого отчета».")
    if not fn:
        raise HTTPException(404, "Этот формат не создавался — включите его в настройках «Отчет» → «Форматы отчета»")
    path = os.path.join(core.job_dir(jid), fn)
    # FileResponse открывает путь позже, когда блокировка уже отпущена. Сохраняем снимок
    # до выхода из state_lock, чтобы параллельная пересборка не подменила файл на лету.
    with contextlib.ExitStack() as files:
        snap, size = files.enter_context(_export_snapshot(path, kind, state))
        headers = FileResponse(path, filename=os.path.basename(fn)).headers
        headers["content-length"] = str(size)
        if "accept-ranges" in headers:
            del headers["accept-ranges"]
        # Снимок должен оставаться открытым до передачи последнего блока.
        return StreamingResponse(iter(lambda: snap.read(256 * 1024), b""), headers=headers,
                                 background=BackgroundTask(files.pop_all().close))


@app.get("/job/{jid}/page/{n}.png")
def job_page_img(jid: int, n: int):
    p = os.path.join(core.job_dir(jid), "pages", f"p{n:03d}.png")
    if not os.path.exists(p):
        src = os.path.join(core.job_dir(jid), "source.pdf")    # после восстановления из копии без изображений
        if n < 1 or not os.path.exists(src):
            raise HTTPException(404)
        tmp = f"{p}.{os.getpid()}.{threading.get_ident()}.tmp.png"   # уникально: страницу может рисовать и задание
        try:
            import pymupdf

            from .pipeline.common import pdf_lock, safe_dpi
            dpi = int(core.load_settings().get("page_images_dpi") or 72)
            with pdf_lock(), pymupdf.open(src) as d:
                if n > d.page_count:
                    raise HTTPException(404)
                os.makedirs(os.path.dirname(p), exist_ok=True)
                d[n - 1].get_pixmap(dpi=safe_dpi(d[n - 1], dpi)).save(tmp)
            os.replace(tmp, p)
        except HTTPException:
            raise
        except TimeoutError:
            raise HTTPException(503, "Сервер занят обработкой PDF — обновите страницу через минуту")
        except Exception:  # noqa
            raise HTTPException(404)
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
    return FileResponse(p, media_type="image/png")


@app.get("/job/{jid}/crop/{n}.png")
def job_crop(jid: int, n: int, r: str = ""):
    """Фрагмент страницы (миниатюра картинки из блока «Изображения»)."""
    import math
    try:
        x0, y0, x1, y1 = (float(v) for v in r.split(",")[:4])
    except ValueError:
        raise HTTPException(400)
    if not all(math.isfinite(v) and abs(v) < 1e6 for v in (x0, y0, x1, y1)):
        raise HTTPException(400)
    src = os.path.join(core.job_dir(jid), "source.pdf")
    if not os.path.exists(src):
        raise HTTPException(404)
    from .pipeline.common import pdf_lock
    try:
        with pdf_lock():
            png = _crop_png(src, n, x0, y0, x1, y1)
    except TimeoutError:
        raise HTTPException(503, "Сервер занят обработкой PDF — обновите страницу через минуту")
    return Response(png, media_type="image/png", headers={"Cache-Control": "private, max-age=86400"})


def _crop_png(src, n, x0, y0, x1, y1):
    import pymupdf
    with pymupdf.open(src) as d:
        if not 1 <= n <= d.page_count:
            raise HTTPException(404)
        page = d[n - 1]
        clip = pymupdf.Rect(x0, y0, x1, y1) & page.rect
        if clip.is_empty or clip.width < 5 or clip.height < 5:
            raise HTTPException(400)
        zoom = min(2.0, 160.0 / max(clip.width, clip.height))
        return page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), clip=clip, alpha=False).tobytes("png")


@app.get("/job/{jid}/checks.xlsx")
def job_checks_xlsx(jid: int):
    """Стандарт оформления и сверка со справочником продукции — отдельной таблицей."""
    import openpyxl
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    from openpyxl.styles import Font

    from .pipeline.exports import safe as _s

    def _safe(v):
        return _s(ILLEGAL_CHARACTERS_RE.sub("", v)) if isinstance(v, str) else v
    with core.state_lock(jid):
        job = core.get_job(jid)
        if not job or job["status"] != "done":
            raise HTTPException(404)
        state = reports.current(job)
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Оформление"
    sty = state.get("style") or {}
    ws.append(["Нарушение", "Подробности", "Страницы", "Доля текста, %", "Пример текста"])
    for i in sty.get("issues") or []:
        ws.append([_safe(i["title"]), _safe(i.get("detail", "")), ", ".join(map(str, i["pages"])), i.get("share"),
                   _safe(i.get("sample", ""))])
    ws2 = wb.create_sheet("Профиль оформления")
    ws2.append(["Что", "Значение", "Доля текста, %"])
    prof = sty.get("profile") or {}
    for f in prof.get("fonts", []):
        ws2.append(["Гарнитура", _safe(", ".join(f.get("names") or [f["family"]])), f["share"]])
    for f in prof.get("sizes", []):
        ws2.append(["Кегль, пт", f["size"], f["share"]])
    for f in prof.get("colors", []):
        ws2.append(["Цвет текста", f["color"], f["share"]])
    ws4 = wb.create_sheet("Изображения")
    ws4.append(["№", "Страница", "Подпись рядом", "Вид"])
    for k, dset in enumerate((state.get("images") or {}).get("duplicates") or [], 1):
        for pl in dset["places"]:
            ws4.append([k, pl["page"], _safe(pl["label"]), "одинаковые" if dset["kind"] == "same" else "похожие"])
    ws3 = wb.create_sheet("Справочник продукции")
    ws3.append(["Стр.", "Замечание", "Подробности", "Артикул", "Как в справочнике", "Строка документа"])
    for i in (state.get("products") or {}).get("issues") or []:
        ws3.append([", ".join(map(str, i.get("pages") or [i["page"]])), _safe(i["title"]), _safe(i["detail"]), _safe(i["article"]), _safe(i.get("suggest", "")),
                    _safe(i.get("text", ""))])
    for w in (ws, ws2, ws3, ws4):
        for c in w[1]:
            c.font = Font(bold=True)
        for col, width in zip("ABCDEF", (40, 50, 20, 22, 22, 60)):
            w.column_dimensions[col].width = width
        w.freeze_panes = "A2"
    buf = io.BytesIO()
    wb.save(buf)
    name = f"Проверки_оформления_{jid}.xlsx"
    return Response(buf.getvalue(), media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


def _indesign(jid, accepted_only=False):
    from .pipeline import indesign
    job = core.get_job(jid)
    if not job:
        raise HTTPException(404, "Отчет еще не готов")
    st = core.load_settings()
    state = reports.current(job)
    st.update(state.get("report_options", {}))
    js, _ = indesign.build(run.report_findings(state, st), job["name"], jid,
                           (st.get("service_url") or "").rstrip("/") + f"/job/{jid}" if st.get("service_url") else "",
                           accepted_only)
    name = re.sub(r'[\\/:*?"<>|\x00-\x1f]', "_", f"{job['name']}_правки_InDesign.jsx")[-150:]
    return js, name


@app.get("/job/{jid}/indesign.jsx")
@app.get("/api/jobs/{jid}/indesign.jsx")
def job_indesign(request: Request, jid: int, accepted: int = 0):
    """Скрипт правок для Adobe InDesign: вносит исправления в макет, отмечает места для проверки."""
    with core.state_lock(jid):
        js, name = _indesign(jid, bool(accepted))
    users.audit(request, "download", jid, "скрипт правок InDesign")
    return Response(js.encode("ascii"), media_type="application/javascript",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(name)}"})


@app.get("/job/{jid}/zip")
def job_zip(jid: int):
    with core.state_lock(jid):
        job = core.get_job(jid)
        if not job:
            raise HTTPException(404)
        return _job_zip(jid, reports.current(job))


def _job_zip(jid, state):
    hide_docx = not state["verify"].get("ok") and not core.load_settings().get("report_allow_unverified")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for kind, fn in state["verify"].get("files", {}).items():
            if kind == "docx" and hide_docx:             # п. 0.9: непринятый отчет не выдается
                continue
            p = os.path.join(core.job_dir(jid), fn)
            with _export_snapshot(p, kind, state) as (snap, _), z.open(os.path.basename(fn), "w") as dest:
                shutil.copyfileobj(snap, dest, length=2**20)
        try:
            js, name = _indesign(jid)
            z.writestr(name, js)
        except Exception:  # noqa — скрипт InDesign в архиве необязателен
            pass
    return Response(buf.getvalue(), media_type="application/zip",
                    headers={"Content-Disposition": f"attachment; filename=report_{jid}.zip"})


def _idle_job(jid, request=None):
    job = core.get_job(jid)
    if not job:
        raise HTTPException(404)
    if request and not _may_manage(request, job):
        raise HTTPException(403, "Удалять и перезапускать чужие задания может корректор или администратор")
    if job["status"] in ("running", "uploading"):
        raise HTTPException(409, "Задание сейчас выполняется — дождитесь окончания проверки или остановите его "
                                 "кнопкой «Остановить»")
    return job


def _confirmed_job(request, jid, generation, revision, stage):
    """Вызывается под state_lock вплоть до смены статуса. Подтверждение относится к увиденной версии."""
    job = _idle_job(jid, request)
    _check_action(job, generation)
    # Старые формы с одним номером проверки не показывали последующие решения и согласование.
    # Неверсионированные вызовы прежних клиентов остаются совместимыми до восстановления.
    versioned = generation is not None or revision is not None or stage is not None
    if versioned and ((revision if revision is not None else 0) != job["revision"]
                      or (stage or "pending") != (job.get("wf_state") or "pending")):
        raise HTTPException(409, "Изменились решения или этап согласования. Обновите страницу и подтвердите действие заново")
    return job


@app.post("/job/{jid}/delete")
def job_delete(request: Request, jid: int, generation: int | None = Form(None),
               revision: int | None = Form(None), stage: str | None = Form(None)):
    with core.state_lock(jid):
        job = _confirmed_job(request, jid, generation, revision, stage)
        if not core.claim_idle(jid, "deleting"):
            raise HTTPException(409, "Задание сейчас выполняется — дождитесь окончания проверки")
        core.delete_job(jid)
    analytics.decisions_changed()
    users.audit(request, "job_delete", jid, job["name"])
    return RedirectResponse("/jobs", status_code=303)


@app.post("/job/{jid}/restart")
def job_restart(request: Request, jid: int, generation: int | None = Form(None),
                revision: int | None = Form(None), stage: str | None = Form(None)):
    with core.state_lock(jid):
        job = _confirmed_job(request, jid, generation, revision, stage)
        _source(job)
        if not core.restart_job(jid, request):
            raise HTTPException(409, "Задание сейчас выполняется — дождитесь окончания проверки")
    users.audit(request, "job_restart", jid, job["name"])
    analytics.decisions_changed()
    return RedirectResponse(f"/job/{jid}", status_code=303)


# ------------------------------------------------------------------ API заданий
@app.get("/api/health")
async def health():
    """Без обращения к диску и базе и без пула потоков: проверка состояния (Docker HEALTHCHECK, обновление)
    отвечает, даже когда все потоки пула заняты долгими запросами."""
    return {"status": "ok", "version": core.VERSION, "build": core.BUILD}


@app.get("/api/jobs")
def api_jobs(request: Request):
    return [_public_job(j) for j in core.list_jobs(200, owner=users.own_only(request.state.user))]


def _public_job(job):
    row = {k: v for k, v in job.items() if k not in ("settings", "wf_digest", "source_sha256", "restore_base")}
    row["generation"] = core.edit_generation(job)
    row["report_dirty"] = reports.dirty(job)
    if row["report_dirty"]:
        row.update(verify_ok=0, verify_score="")
    return row


@app.post("/api/jobs")
async def api_create(request: Request, file: Annotated[list[UploadFile], File()], profile: str = Form(""), mode: str = Form(""),
                     author: str = Form(""), department: str = Form(""), doc_type: str = Form("")):
    ids = await _create_jobs(request, file, profile, mode, "", author, department, doc_type)
    if not ids:
        raise HTTPException(400, "Нет файлов для проверки: принимаются PDF, DOCX, DOC, ODT, RTF и ZIP с ними")
    return {"jobs": ids}


@app.get("/api/jobs/{jid}")
def api_job(jid: int):
    with core.state_lock(jid):
        return _job_info(jid)


def _job_info(jid):
    job = core.get_job(jid)
    if not job:
        raise HTTPException(404)
    job = _public_job(job)
    state = reports.load_checked(jid) if job["status"] == "done" else None
    if state:
        job["verify"] = {k: state["verify"].get(k) for k in ("ok", "passed", "total", "files")}
        job["findings_list"] = state["findings"]
        job["coverage"] = state.get("coverage")
        pf = state.get("preflight") or {}
        if "ocr_disabled" in pf:  # Старые отчеты объединяли отключенный OCR и отсутствие текста.
            job["ocr"] = {k: pf.get("ocr_" + k, []) for k in ("done", "failed", "skipped", "disabled")}
            job["ocr"]["empty"] = pf.get("empty", [])
        if job["report_dirty"]:
            job["verify"] = None
    return job


@app.get("/api/jobs/{jid}/report")
def api_report(jid: int, format: str = "docx"):
    return job_file(jid, format)


async def json_body(request, default=None):
    try:
        body = await request.json()
    except ValueError:
        # Пустое тело совместимо со старыми клиентами. Поврежденный JSON не должен
        # запускать пересборку без переданного номера версии.
        if default is not None and not (await request.body()).strip():
            return default
        raise HTTPException(400, "Ожидается JSON")
    if not isinstance(body, dict):
        raise HTTPException(400, "Ожидается JSON-объект")
    return body


def _editable(jid, body):
    job = core.get_job(jid)
    if not job:
        raise HTTPException(404)
    try:
        reports.check(job, body.get("generation"), body.get("revision"))
    except reports.Conflict as exc:
        raise HTTPException(409, str(exc)) from exc
    return job


def _edit_finding(jid, fid, body):
    with core.state_lock(jid):
        job = _editable(jid, body)
        state = reports.load_checked(jid)
        for f in state["findings"]:
            if f["id"] == fid:
                if body.get("status") in ("new", "accepted", "rejected"):
                    f["status"] = body["status"]
                    f.pop("auto", None)                # решение корректора — настоящее, учитывается в обучении
                new = {k: run.clean(yo(body[k])).strip()[:2000] for k in ("fix", "good", "note")
                       if isinstance(body.get(k), str)}          # «ё» → «е» и без управляющих знаков (проверка 25)
                if "note" in new and not new["note"]:
                    raise HTTPException(400, "Пояснение не может быть пустым")
                typ = body.get("type") if body.get("type") in TYPES else f.get("type")
                fix, good = new.get("fix", f.get("fix") or ""), new.get("good", f.get("good") or "")
                if typ != AUTHOR and good not in ("", "—") and any(part not in fix for part in good.split(" … ")):
                    raise HTTPException(400, "«Как правильно» (выделенный фрагмент) должно входить в исправленную цитату")
                for k, v in new.items():
                    if v != f.get(k) and k in ("fix", "good"):
                        f.setdefault("orig_" + k, f.get(k))
                        f["edited"] = True
                        f.pop("edits", None)
                    f[k] = v
                if body.get("type") in TYPES:
                    f["type"] = body["type"]
                reports.mark_dirty(job)
                core.save_state(jid, state)
                return {"ok": True, "finding": f, "revision": job["revision"]}
    raise HTTPException(404)


@app.post("/api/jobs/{jid}/findings/{fid}")
async def api_finding(jid: int, fid: int, request: Request):
    if not users.can(request.state.user, "review"):
        raise HTTPException(403, "Отмечать замечания может корректор или администратор")
    body = await json_body(request)
    res = await run_in_threadpool(_edit_finding, jid, fid, body)
    analytics.decisions_changed()
    users.audit(request, "finding", f"{jid}/{fid}", {k: v for k, v in body.items() if k in ("status", "fix", "good", "type")})
    return res


def _rebuild(jid, summary, body):
    with core.state_lock(jid):
        job = _editable(jid, body)
        return reports.rebuild(job, reports.load_checked(jid), summary, new_revision=True)


@app.post("/api/jobs/{jid}/rebuild")
async def api_rebuild(jid: int, request: Request):
    if not users.can(request.state.user, "review"):
        raise HTTPException(403, "Пересобирать отчет может корректор или администратор")
    body = await json_body(request, {})
    summary = body.get("summary") if isinstance(body.get("summary"), str) else None
    v = await run_in_threadpool(_rebuild, jid, summary, body)
    users.audit(request, "rebuild", jid, f"{v.get('passed')}/{v.get('total')}")
    return {"ok": v.get("ok"), "passed": v.get("passed"), "total": v.get("total"), "count": v.get("count"),
            "checks": v.get("checks")}


# ------------------------------------------------------------------ аналитика и тренды
def _q(request):
    q = dict(request.query_params)
    q.pop("owner", None)
    own = users.own_only(getattr(request.state, "user", None))
    if own is not None:
        q["owner"] = own                               # автор видит аналитику только своих документов
    return q


@app.get("/analytics/report.pdf")
async def analytics_report_pdf(request: Request):
    """Отчет для руководства за выбранный период и фильтры (те же параметры, что у страницы аналитики)."""
    from . import report_pdf
    q = _q(request)
    q.setdefault("period", "30")
    pdf = await run_in_threadpool(report_pdf.build, q)
    users.audit(request, "mgmt_report", "скачан", {k: v for k, v in q.items() if isinstance(v, str)})
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(report_pdf.filename())}"})


@app.get("/analytics", response_class=HTMLResponse)
def analytics_page(request: Request):
    return tpl.TemplateResponse(request, "analytics.html", ctx(request, "analytics"))


@app.get("/trends", response_class=HTMLResponse)
def trends_page(request: Request):
    return tpl.TemplateResponse(request, "trends.html", ctx(request, "trends"))


@app.get("/api/analytics")
def api_analytics(request: Request):
    return JSONResponse(analytics.nan_safe(analytics.analytics(_q(request))))


@app.get("/api/trends")
def api_trends(request: Request):
    return JSONResponse(analytics.nan_safe(analytics.trends(_q(request))))


@app.get("/api/analytics/findings")
def api_explore(request: Request, limit: int = 200, offset: int = 0):
    return JSONResponse(analytics.explore(_q(request), max(1, min(limit, 2000)), max(0, offset)))


def _export(sheets, fmt, base):
    stamp = dt.date.today().isoformat()
    if fmt == "csv":
        return Response(analytics.to_csv(sheets), media_type="text/csv; charset=utf-8",
                        headers={"Content-Disposition": f"attachment; filename={base}_{stamp}.csv"})
    return Response(analytics.to_xlsx(sheets, base), headers={"Content-Disposition": f"attachment; filename={base}_{stamp}.xlsx"},
                    media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")


@app.get("/api/analytics/export")
def api_analytics_export(request: Request, format: str = "xlsx"):
    q = _q(request)
    if format == "json":
        return JSONResponse(analytics.nan_safe(analytics.analytics(q)),
                            headers={"Content-Disposition": "attachment; filename=korrektor_analytics.json"})
    if format == "findings":
        ex = analytics.explore(q, 10 ** 6)
        head = ["Задание", "Документ", "Дата", "Стр.", "Тип", "Правило", "Источник", "Ошибка", "Как правильно",
                "Статус", "Системно, мест"]
        rows = [[r["job"], r["name"], r["created"], r["page"], r["type"], r["rule_label"], r["source_label"], r["bad"],
                 r["good"], analytics.STATUS.get(r["status"], r["status"]), r["systemic"] or ""] for r in ex["rows"]]
        return _export([("Замечания", head, rows)], q.get("as", "xlsx"), "korrektor_findings")
    return _export(analytics.export_rows(analytics.analytics(q)), format, "korrektor_analytics")


@app.get("/api/trends/export")
def api_trends_export(request: Request, format: str = "xlsx"):
    t = analytics.trends(_q(request))
    if format == "json":
        return JSONResponse(analytics.nan_safe(t), headers={"Content-Disposition": "attachment; filename=korrektor_trends.json"})
    return _export(analytics.trend_rows(t), format, "korrektor_trends")


@app.post("/api/analytics/whitelist")
async def api_whitelist(request: Request):
    """Добавить слова в белый список словаря (из таблицы «Слова вне словаря»)."""
    body = await json_body(request)
    words = body.get("words") if isinstance(body.get("words"), list) else []
    words = [w.strip() for w in words[:500] if isinstance(w, str) and re.fullmatch(r"[\w\-]{2,40}", w.strip())]
    added = []

    def upd(st):
        cur = (st.get("whitelist") or "").split()
        low = {w.lower() for w in cur}
        for word in words:
            if word.lower() not in low:
                low.add(word.lower())
                added.append(word)
        st["whitelist"] = " ".join(cur + added)
    core.update_settings(upd)
    users.audit(request, "whitelist", ", ".join(added))
    return {"ok": True, "added": added}


@app.post("/api/analytics/glossary")
async def api_glossary(request: Request):
    """Добавить пару «правильно: неправильно» в глоссарий компании (из таблицы «Повторяющиеся ошибки»)."""
    body = await json_body(request)
    good, bad = str(body.get("good", "")).strip(), str(body.get("bad", "")).strip()
    if not good or not bad or good == bad or any(c in good + bad for c in ":\n,") or len(good + bad) > 120:
        raise HTTPException(400, "Нужны непустые «правильно» и «неправильно» без двоеточий, запятых и переводов строк")
    res = {"added": True}

    def upd(st):
        lines = (st.get("glossary") or "").splitlines()
        for i, ln in enumerate(lines):
            if ":" in ln and ln.split(":", 1)[0].strip().lower() == good.lower():
                wrong = [w.strip() for w in ln.split(":", 1)[1].split(",") if w.strip()]
                if bad.lower() in (w.lower() for w in wrong):
                    res["added"] = False
                    return
                lines[i] = f"{ln.split(':', 1)[0].strip()}: " + ", ".join(wrong + [bad])
                break
        else:
            lines.append(f"{good}: {bad}")
        st["glossary"] = "\n".join(lines)
    core.update_settings(upd)
    if res["added"]:
        users.audit(request, "glossary", f"{good}: {bad}")
    return {"ok": True, "added": res["added"]}


@app.post("/api/analytics/bulk")
async def api_bulk(request: Request):
    """Массовая отметка замечаний из обозревателя: [{job, id}] + status; затронутые отчеты пересобираются."""
    body = await json_body(request)
    status = body.get("status")
    if status not in ("new", "accepted", "rejected"):
        raise HTTPException(400, "status: new | accepted | rejected")
    items = collections.defaultdict(set)
    versions = {}
    rows = body.get("items")
    if not isinstance(rows, list) or len(rows) > 5000:
        raise HTTPException(400, "items: ожидается список не более чем из 5000 замечаний")
    for it in rows:
        try:
            if not isinstance(it, dict) or any(type(it[k]) not in (int, str) for k in ("job", "id")):
                raise ValueError
            jid, fid = int(it["job"]), int(it["id"])
            if not (0 < jid < 2**63 and 0 < fid < 2**63):
                raise ValueError
            version = {k: it.get(k) for k in ("generation", "revision")}
            if versions.setdefault(jid, version) != version:
                raise HTTPException(409, "В списке разные версии одного задания")
            items[jid].add(fid)
        except (KeyError, TypeError, ValueError) as exc:
            raise HTTPException(400, "Каждое замечание должно содержать целые номера job и id") from exc
    user = getattr(request.state, "user", None)
    if users.own_only(user) is not None:                # разделение по отделам: только видимые задания
        items = {j: v for j, v in items.items() if users.job_visible(user, j)}
    done = await run_in_threadpool(_bulk, items, status, versions)
    analytics.decisions_changed()
    users.audit(request, "bulk", ", ".join(map(str, done)), {"status": status, "changed": sum(done.values())})
    rebuilding = bool(done) and body.get("rebuild", True) is not False
    if rebuilding:
        # отчеты пересобираются в фоне: сотни документов не держат запрос дольше таймаута nginx
        threading.Thread(target=_rebuild_many, args=({j: versions[j]["generation"] or 0 for j in done},), daemon=True).start()
    return {"ok": True, "changed": done, "rebuilding": rebuilding}


def _rebuild_many(jids):
    for jid, generation in jids.items():
        while True:
            with core.service_activity() as admitted:
                if admitted:
                    try:
                        with core.state_lock(jid):
                            job = core.get_job(jid)
                            if (job and job["status"] == "done" and core.edit_generation(job) == generation
                                    and reports.dirty(job) and not reports.locked(job)):
                                reports.rebuild(job, core.load_state(jid))
                    except Exception:  # noqa
                        core.log.exception("фоновая пересборка отчета %s", jid)
                    break
            time.sleep(1)


def _bulk(items, status, versions):
    # Сверяем весь набор до первой записи. При конфликте ни одно решение не меняется.
    if not items:
        return {}
    done = {}
    with core.bulk_state_lock(items):
        jobs = {jid: _editable(jid, versions[jid]) for jid in items}
        # Проверяем весь набор до изменения первого задания. Не держим в памяти
        # одновременно до 5000 больших state.json. Блокировки действуют в обоих проходах.
        for jid, ids in items.items():
            state = reports.load_checked(jid)
            if ids.difference(f["id"] for f in state["findings"]):
                raise reports.Conflict("Список замечаний изменился. Обновите страницу")
        for jid, ids in items.items():
            with core.state_lock(jid):
                state = reports.load_checked(jid)
                n = 0
                for f in state["findings"]:
                    if f["id"] in ids and f.get("status") != status:
                        f["status"] = status
                        f.pop("auto", None)
                        n += 1
                if not n:
                    continue
                reports.mark_dirty(jobs[jid])
                core.save_state(jid, state)
                done[jid] = n
    return done


# ------------------------------------------------------------------ настройки
def grouped():
    return [(g, t, d, [s for s in S if s["group"] == g]) for g, t, d in GROUPS]


@app.get("/settings", response_class=HTMLResponse)
def settings_page(request: Request, saved: int = 0, applied: str = "", bsaved: str = "", berror: str = "",
                  psaved: str = "", perror: str = ""):
    st = core.load_settings()
    initial = st.copy()
    if applied and applied in PROFILES:
        st.update(profile_overrides(applied))
    prompt_info = run_prompt_info()
    from . import backup as _bk
    bstat, blist = _bk.status(), _bk.listing(st)
    return tpl.TemplateResponse(request, "settings.html", ctx(request, "settings", groups=grouped(), vals=st, initial=initial, saved=saved,
                                                              applied=applied, prompt=prompt_info,
                                                              bstat=bstat, blist=blist[:15], bsaved=bsaved[:80],
                                                              berror=berror[:300], psaved=psaved[:20],
                                                              perror=perror[:300], pref=_products_info()))


def _products_info():
    from .pipeline import products
    ref = products.summary(products.PATH())
    if not ref:
        return {"items": 0, "sync": products.sync_status()} if products.sync_status() else None
    return {"file": ref["file"], "items": ref["items"], "units": ref["units"],
            "time": dt.datetime.fromtimestamp(ref["mtime"]).strftime("%d.%m.%Y %H:%M"), "sync": products.sync_status()}


def run_prompt_info():
    pd = os.path.join(core.APP_DIR, "prompts")
    custom = core.CUSTOM_PROMPT
    files = sorted(f for f in os.listdir(pd) if f.endswith(".md") and f != "custom_prompt.md")
    active = custom if os.path.exists(custom) else os.path.join(pd, files[-1])
    with open(active, encoding="utf-8") as fh:
        first = fh.readline().strip("# \n")
    return {"name": os.path.basename(active), "title": first, "custom": os.path.exists(custom),
            "size": os.path.getsize(active), "path": active}


def texthash(v):
    import hashlib
    if isinstance(v, list):
        v = sorted(v)  # Порядок флажков формы может отличаться от порядка в настройках.
    return hashlib.sha1(str(v or "").replace("\r\n", "\n").strip().encode()).hexdigest()[:16]


tpl.env.globals["texthash"] = texthash


@app.post("/settings")
async def settings_save(request: Request):
    form = await request.form()
    old = {}

    def upd(st):
        old.update(st)
        for s in S:
            k = s["key"]
            if s["type"] == "secret":
                v = form.get(k, "")
                if v and set(v) != {"•"}:
                    st[k] = v.strip()
                elif form.get(k + "__clear"):
                    st[k] = ""
                continue
            # Только присутствие поля в форме отличает снятый флажок от пропущенной настройки.
            original = form.get("h__" + k)
            if k not in form and (not original or s["type"] not in ("bool", "multi")):
                continue
            value = core.coerce(k, form.getlist(k) if s["type"] == "multi" else form.get(k))
            if original != texthash(value):
                st[k] = value  # Не затираем более свежую запись из другой вкладки.
    st = core.update_settings(upd)
    core.apply_log_level(st)
    changed = [k for k in SCHEMA if old.get(k) != st.get(k)]
    users.audit(request, "settings", ", ".join(changed)[:300],
                {k: ("***" if SCHEMA[k]["type"] == "secret" else st.get(k)) for k in changed[:30]})
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.get("/settings/export")
def settings_export(secrets_too: int = 0):
    st = core.load_settings()
    if not secrets_too:
        for s in S:
            if s["type"] == "secret":
                st[s["key"]] = ""
    return Response(json.dumps(st, ensure_ascii=False, indent=1), media_type="application/json",
                    headers={"Content-Disposition": "attachment; filename=korrektor-settings.json"})


@app.post("/settings/import")
async def settings_import(request: Request, file: Annotated[UploadFile, File()]):
    try:
        data = json.loads((await file.read()).decode("utf-8-sig"))
        if not isinstance(data, dict):
            raise TypeError
    except Exception:  # noqa
        raise HTTPException(400, "Файл не является выгрузкой настроек Корректора (ожидается JSON-объект)")
    def upd(st):
        for k, v in data.items():
            if k in SCHEMA and not (SCHEMA[k]["type"] == "secret" and not v):
                st[k] = core.coerce(k, v)              # значения проверяются по схеме (в т. ч. списки)
    core.apply_log_level(core.update_settings(upd))
    users.audit(request, "settings_import", file.filename or "")
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.post("/settings/reset")
def settings_reset(request: Request):
    users.audit(request, "settings_reset")

    def upd(st):
        keep = {k: st.get(k) for k in SCHEMA if SCHEMA[k]["type"] == "secret"}
        st.clear()
        st.update(DEFAULTS)
        st.update(keep)
    core.apply_log_level(core.update_settings(upd))
    return RedirectResponse("/settings?saved=1", status_code=303)


@app.post("/settings/prompt")
def settings_prompt(request: Request, file: Annotated[UploadFile | None, File()] = None, reset: str = Form("")):
    custom = core.CUSTOM_PROMPT
    if reset:
        with core.db() as c:
            c.execute("INSERT OR IGNORE INTO app_meta VALUES('prompt_migrated',1)")
        if os.path.exists(custom):
            os.remove(custom)
    elif file is not None:
        try:
            text = file.file.read().decode("utf-8")
        except UnicodeDecodeError:
            raise HTTPException(400, "Мастер-промпт должен быть текстовым файлом в кодировке UTF-8 (.md)")
        if "МАСТЕР-ПРОМПТ" not in text[:300]:
            raise HTTPException(400, "Файл не похож на мастер-промпт: в первой строке нет «МАСТЕР-ПРОМПТ»")
        tmp = f"{custom}.{os.getpid()}.{threading.get_ident()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp, custom)
    users.audit(request, "prompt", "сброс" if reset else (file.filename if file is not None else ""))
    return RedirectResponse("/settings?saved=1#ai", status_code=303)


@app.get("/settings/prompt/download")
def prompt_download():
    info = run_prompt_info()
    return FileResponse(info["path"], filename=info["name"])


_test_ai_lock = threading.Lock()


@app.post("/settings/test-ai")
def test_ai(full: int = 0):
    """Проверка связи с моделью; full=1 — с настоящим мастер-промптом (время чтения промпта, контекст, формат).
    Одновременно — одна проверка: повторные нажатия, пока модель занята, не занимают потоки сервиса."""
    from .pipeline import llm
    if not _test_ai_lock.acquire(blocking=False):
        return {"ok": False, "error": "Проверка связи уже выполняется — дождитесь ее результата"}
    try:
        st = core.load_settings()
        ok, lines = llm.diagnose(st, bool(full))
    finally:
        _test_ai_lock.release()
    text = "\n".join(lines)[:3000]
    return {"ok": True, "answer": text} if ok else {"ok": False, "error": text}


@app.post("/settings/test-lt")
def test_lt():
    import httpx
    st = core.load_settings()
    try:
        r = httpx.post(st["lt_url"].rstrip("/") + "/v2/check", data={"text": "Это тестовый текст текст.",
                                                                    "language": "ru-RU"}, timeout=20)
        r.raise_for_status()
        return {"ok": True, "answer": f"LanguageTool отвечает, найдено замечаний: {len(r.json().get('matches', []))}"}
    except Exception as e:  # noqa
        return {"ok": False, "error": str(e)[:300]}


@app.post("/settings/token")
def new_token(request: Request):
    users.audit(request, "token")
    st = core.update_settings(lambda s: s.__setitem__("api_token", secrets.token_hex(24)))
    return {"token": st["api_token"]}


# ------------------------------------------------------------------ документация
def render_md(name, single=False):
    with open(os.path.join(DOCS_DIR, name + ".md"), encoding="utf-8") as fh:
        text = fh.read()
    text = re.sub(r"\]\(images/", "](/docs-files/images/", text)
    if single:
        text = re.sub(r"\]\((\w+)\.md(#[^)]+)?\)", lambda m: f"]({m.group(2) or '#doc-' + m.group(1)})", text)
    else:
        text = re.sub(r"\]\((\w+)\.md(#[^)]+)?\)", lambda m: f"](/docs/{m.group(1)}{m.group(2) or ''})", text)
    html = markdown.markdown(text, extensions=["tables", "fenced_code", "toc", "attr_list", "admonition"],
                             extension_configs={"toc": {"slugify": slugify_unicode}})
    return re.sub(r'<pre><code class="language-mermaid">(.*?)</code></pre>',
                  lambda m: '<pre class="mermaid">' + m.group(1) + "</pre>", html, flags=re.DOTALL)


@app.get("/docs/all", response_class=HTMLResponse)
def docs_all(request: Request):
    html = "".join(f'<section id="doc-{n}" style="page-break-before:always">{render_md(n, True)}</section>' for n, _ in DOC_PAGES)
    return tpl.TemplateResponse(request, "docs.html", ctx(request, "docs", html=html, pages=DOC_PAGES, current="all",
                                                          title="Вся документация"))


@app.get("/docs", response_class=HTMLResponse)
@app.get("/docs/{name}", response_class=HTMLResponse)
def docs(request: Request, name: str = "index"):
    names = dict(DOC_PAGES)
    if name not in names:
        raise HTTPException(404)
    return tpl.TemplateResponse(request, "docs.html", ctx(request, "docs", html=render_md(name), pages=DOC_PAGES,
                                                          current=name, title=names[name]))


@app.get("/about", response_class=HTMLResponse)
def about(request: Request):
    return RedirectResponse("/docs/methodology", status_code=303)


admin.setup(app, tpl, ctx)
