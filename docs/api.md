# REST API и интеграция

Через API документы можно отправлять на проверку из других систем: СЭД, 1С, корпоративного портала, скриптов. Интерактивное описание всех методов (OpenAPI) открывается по адресу `/api/docs`.

## 1. Доступ

1. Откройте **Настройки → Система и безопасность → Токен REST API** и нажмите **«Сгенерировать»**. Скопируйте токен.
2. Передавайте его в заголовке каждого запроса:

```
Authorization: Bearer <токен>
```

Без токена API доступен только из браузера после входа.

## 2. Методы

| Метод | Адрес | Назначение |
|---|---|---|
| GET | `/api/health` | проверка работы (без авторизации) |
| POST | `/api/jobs` | загрузить один или несколько PDF, DOCX, DOC, ODT, RTF или ZIP; поля формы: `file` (повторяемое), `profile`, `mode`, `author`, `department`, `doc_type` |
| GET | `/api/jobs` | список последних заданий |
| GET | `/api/jobs/{id}` | состояние задания, результат проверки, список замечаний |
| GET | `/api/jobs/{id}/report?format=docx` | скачать отчет: `docx`, `pdf_annot`, `xlsx`, `csv`, `json`, `docx_review` (правки в исходном Word) |
| POST | `/api/jobs/{id}/findings/{fid}` | изменить замечание: `{"status": "accepted" \| "rejected" \| "new", "fix": "…", "good": "…", "note": "…", "type": "…"}` |
| POST | `/api/jobs/{id}/rebuild` | пересобрать отчет; необязательно `{"summary": "…"}` |
| GET | `/api/jobs/{id}/log?offset=N` | журнал обработки в реальном времени: новые строки с позиции `offset` (в байтах; первый запрос — `0`), а также `status`, `progress`, `step`, `error`, `idle` — сколько секунд задание не подавало признаков работы. В ответе `offset` для следующего запроса; `reset: true` — журнал начат заново (документ проверяется повторно) |
| POST | `/api/jobs/{id}/cancel?generation=…` | остановить задание: `{"ok": true, "result": "stopped"}` — снято из очереди, `"stopping"` — останавливается (1–2 с); 409 — уже завершено |
| GET | `/api/jobs/{id}/log.txt` | журнал обработки целиком (текст) |
| GET | `/api/jobs/{id}/indesign.jsx` | скрипт правок для Adobe InDesign; `?accepted=1` — только принятые замечания |
| POST | `/api/jobs/{id}/workflow` | шаг согласования: `{"action": "take" \| "return" \| "approve" \| "sign" \| "fixed" \| "reopen", "comment": "…"}` → `{"ok": true, "state": "approved", "label": "согласован корректором"}`; 409 — шаг сейчас невозможен (в `error` — почему) |
| GET | `/api/compare?a=ID&b=ID` | сравнение двух версий: сколько исправлено, осталось, новых; `details` — построчно |
| GET | `/api/compare/lang?a=ID&b=ID` | сверка языковых версий (RU/EN): расхождения значений с единицами, чисел и обозначений изделий по страницам |
| POST | `/api/products?name=файл.csv` | обновить справочник продукции: тело — CSV (или multipart с полем `file`, CSV/XLSX); см. [Стандарт оформления и справочник](standards.md#автоматическое-обновление-из-1с) |
| GET | `/metrics` | метрики Prometheus (см. [Уведомления и интеграции](integrations.md#10-мониторинг-метрики-prometheus)) |

### Защита от устаревших изменений

Получите `generation` и `revision` через `GET /api/jobs/{id}`. Передавайте оба числа при изменении замечаний, пересборке и согласовании. Для массовой отметки добавляйте их в каждый объект массива `items`. Номер проверки `generation` обязателен после первого перезапуска проверки и после восстановления из копии. При каждом восстановлении он меняется. Заново запросите его через API и передайте также в параметре запроса при остановке задания. Значение может превышать 32 бита. Поле `revision` защищает от одновременного редактирования в двух вкладках. Используйте новую версию из ответа после сохранения.

Если сервер вернул HTTP 409, обновите данные и заново проверьте выбранные замечания. Старый номер строки после перезапуска может указывать на другой фрагмент. При `report_dirty=true` решения уже сохранены. Скачивание обновит отчет. Явная пересборка позволяет указать новый итог. Согласованный и утвержденный отчеты защищены от правок до действия `reopen`.

В `coverage` проверяйте `partial`, список страниц без доступного текста `unread_pages` и число прочитанных страниц `checked_pages`. Поля `found`, `included` и `excluded` показывают, сколько замечаний найдено, включено в отчет и исключено.

В ответе `GET /api/jobs/{id}` для новых заданий с техническим контролем или распознаванием есть объект `ocr`. В нем номера страниц распределены по результату. В `done` попадают страницы с распознанным текстом, в `skipped` — страницы, где распознавание не дало надежного основного текста, в `failed` — страницы со сбоем OCR. В `disabled` перечислены страницы, для которых распознавание выключено, в `empty` — пустые листы. В старых заданиях этого объекта может не быть.

При сравнении версий `unverified` показывает число замечаний, которые нельзя проверить на непрочитанных страницах новой версии. При языковой сверке смотрите `a.unread_pages` и `b.unread_pages`. Пока есть такие страницы, `ok` равно `false`, даже если список расхождений пуст.

### Аналитика и тренды

| Метод | Адрес | Назначение |
|---|---|---|
| GET | `/api/analytics` | все показатели и данные графиков раздела «Аналитика» |
| GET | `/api/analytics/findings?limit=200&offset=0` | замечания из всех документов (обозреватель); дополнительно `text` — поиск, `bad` — точная ошибка |
| GET | `/api/analytics/export?format=xlsx` | выгрузка: `xlsx`, `csv`, `json`; `format=findings&as=xlsx` — список замечаний |
| POST | `/api/analytics/bulk` | массовая отметка: `{"status": "accepted", "items": [{"job": 17, "id": 3, "generation": 0, "revision": 2}], "rebuild": true}` |
| POST | `/api/analytics/whitelist` | добавить слова в белый список: `{"words": ["гидромодуль"]}` |
| POST | `/api/analytics/glossary` | добавить пару в глоссарий: `{"good": "рым-болт", "bad": "рым болт"}` |
| GET | `/api/trends` | данные раздела «Тренды»; дополнительно `gran` = `day` \| `week` \| `month` |
| GET | `/api/trends/export?format=xlsx` | выгрузка трендов: `xlsx`, `csv`, `json` |
| GET | `/control` | страница «Контроль разбора» (браузер) |
| GET | `/analytics/report.pdf?period=30` | отчет для руководства в PDF с теми же фильтрами (только из браузера, вход по сеансу) |

Массовая отметка принимает до 5000 элементов за запрос. Передавайте для каждого элемента целые положительные номера `job` и `id`, а также актуальные `generation` и `revision`. Если список слишком длинный или номер некорректен, сервер возвращает HTTP 400. Если данные задания повреждены или версия устарела, сервер возвращает HTTP 409 до применения решений. Загрузите свежий список замечаний и проверьте выбранные позиции.

Фильтры аналитики и трендов передаются параметрами адреса: `period` (`7`, `30`, `90`, `180`, `365`, `all`, `custom`), `from` и `to` (ГГГГ-ММ-ДД, для `custom`), `q` (часть названия), `family`, `batch`, `job`, `type`, `source` (`typo`, `codes`, `house`, `data`, `spell`, `lt`, `ai`, `batch`, `cand`), `status` (`new`, `accepted`, `rejected`), `rule`.

```bash
# плотность ошибок по месяцам за год — в JSON
curl -s -H "Authorization: Bearer $TOKEN" "$URL/api/trends?gran=month&period=365" | python3 -c \
  'import json,sys; t=json.load(sys.stdin); print(list(zip(t["labels"], t["series"]["density"])))'
```

Токен API открывает только адреса `/api/…` и `/metrics` и действует с правами корректора (при разделении по отделам видит документы всех отделов); страницы настроек, пользователей и журнала через токен недоступны. Действия по токену записываются в журнал от имени `api`.

Обратная связь без опроса: вебхук сам сообщает о готовом отчете (см. [Уведомления и интеграции, п. 4](integrations.md#4-вебхук-для-сэд-1с-битрикс24-n8n)).

Состояния задания (`status`): `queued` — в очереди, `running` — выполняется (`progress` от 0 до 1, `step` — этап), `done` — готово, `failed` — ошибка (`error`).

## 3. Примеры

### curl (Linux, macOS, Windows 10+)

```bash
TOKEN=ваш_токен
URL=http://korrektor.local
# отправить документ
curl -s -H "Authorization: Bearer $TOKEN" -F "file=@Каталог.pdf" -F "profile=strict" $URL/api/jobs
# {"jobs":[17]}
# дождаться и скачать отчет
while [ "$(curl -s -H "Authorization: Bearer $TOKEN" $URL/api/jobs/17 | python3 -c 'import json,sys;print(json.load(sys.stdin)["status"])')" != "done" ]; do sleep 5; done
curl -s -H "Authorization: Bearer $TOKEN" -o отчет.docx "$URL/api/jobs/17/report?format=docx"
```

### Python

```python
import time, requests

URL, TOKEN = "http://korrektor.local", "ваш_токен"
H = {"Authorization": f"Bearer {TOKEN}"}

with open("Каталог.pdf", "rb") as f:
    job = requests.post(f"{URL}/api/jobs", headers=H, files={"file": f}).json()["jobs"][0]

while (st := requests.get(f"{URL}/api/jobs/{job}", headers=H).json())["status"] not in ("done", "failed"):
    print(st["step"], round(st["progress"] * 100), "%")
    time.sleep(5)

print("Замечаний:", st["findings"], "проверка:", st["verify_score"])
open("отчет.docx", "wb").write(requests.get(f"{URL}/api/jobs/{job}/report", headers=H, params={"format": "docx"}).content)
```

### PowerShell

```powershell
$URL = "http://korrektor.local"; $H = @{ Authorization = "Bearer ваш_токен" }
$r = Invoke-RestMethod -Uri "$URL/api/jobs" -Method Post -Headers $H -Form @{ file = Get-Item ".\Каталог.pdf" }
$id = $r.jobs[0]
do { Start-Sleep 5; $s = Invoke-RestMethod -Uri "$URL/api/jobs/$id" -Headers $H } until ($s.status -in "done","failed")
Invoke-WebRequest -Uri "$URL/api/jobs/$id/report?format=docx" -Headers $H -OutFile ".\отчет.docx"
```

### Журнал обработки в реальном времени

```python
import time, requests
H = {"Authorization": "Bearer <токен>"}
off = 0
while True:
    j = requests.get(f"{URL}/api/jobs/{jid}/log", params={"offset": off}, headers=H).json()
    print(j["text"], end="")
    off = j["offset"]
    if j["status"] in ("done", "failed"):
        break
    time.sleep(2)
```

## 4. Пример ответа `/api/jobs/{id}`

```json
{
  "id": 17, "name": "Каталог", "status": "done", "progress": 1.0, "step": "Готово",
  "pages": 54, "findings": 29, "verify_ok": 1, "verify_score": "25/25",
  "verify": {"ok": true, "passed": 25, "total": 25,
             "files": {"docx": "Каталог_корректура.docx", "pdf_annot": "Каталог_корректура_пометки.pdf"}},
  "findings_list": [
    {"id": 1, "page": 2, "clause": "текст", "type": "Орфография", "src": "ГОСТ P ISO 9001",
     "bad": "ГОСТ P", "fix": "ГОСТ Р ISO 9001", "good": "ГОСТ Р", "status": "new", "rule": "latin",
     "note": "Одиночная латинская буква в русском тексте…"}
  ]
}
```

## 5. Ошибки

Все ошибки API возвращаются в JSON с полем `error` — описанием на русском:

| Код | Когда | Пример |
|---|---|---|
| 400 | неверный запрос | `{"error": "Ожидается JSON"}` |
| 401 | нет токена или сеанса | `{"error": "требуется авторизация"}` |
| 403 | не хватает прав, чужой отдел, адрес вне разрешенных сетей | `{"error": "Недостаточно прав: роль «автор»"}` |
| 404 | задание или файл не найдены | `{"error": "Задание не найдено"}` |
| 409 | действие сейчас невозможно | `{"error": "Задание сейчас выполняется — дождитесь окончания проверки или остановите его кнопкой «Остановить»"}` |
| 413 | файл слишком большой | `{"error": "Файл каталог.pdf больше 200 МБ"}` |
| 422 | неверные параметры | `{"error": "Неверные данные запроса: «offset» — нужно целое число", "detail": [...]}` |
| 500 | внутренняя ошибка | `{"error": "Внутренняя ошибка сервиса — действие не выполнено. Номер ошибки: a3f09c1e", "error_id": "a3f09c1e"}` — по номеру администратор найдет подробности в журнале службы |
| 503 | идет восстановление из резервной копии | `{"error": "идет восстановление из резервной копии — повторите через минуту"}` |

Для совместимости с прежними версиями в ответах 4xx текст дублируется в поле `detail`.

## 6. Сценарии интеграции

- **Папка-«горячая точка»:** скрипт по расписанию отправляет новые PDF из сетевой папки и кладет отчеты рядом.
- **СЭД:** при переходе документа в статус «На согласовании» отправить PDF и приложить отчет к карточке.
- **Сборка каталога:** после экспорта из InDesign проверить PDF; если в отчете есть замечания типа «Логика», остановить публикацию.
