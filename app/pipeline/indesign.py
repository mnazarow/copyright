"""Скрипт правок для Adobe InDesign (ExtendScript, .jsx).

Каталоги верстают в InDesign, а на проверку присылают PDF. Скрипт переносит результат корректуры обратно в макет:
  * ошибки с готовым исправлением заменяются в тексте (с проверкой окружения, чтобы не задеть похожие места);
  * исправленные места отмечаются условным текстом «Корректор: исправлено» (зеленая подсветка, не печатается);
  * места «Требует проверки автором» и правки, которые не удалось внести, — условием «Корректор: проверить»
    (желтая подсветка) и заметкой InDesign с пояснением;
  * все изменения — одним шагом отмены (Ctrl+Z), итог — в окне и в файле журнала рядом с макетом.

Скрипт написан на ES3 (ExtendScript), все не-ASCII символы записаны как \\uXXXX — кодировка файла не важна.
Запуск: Окно → Служебные программы → Сценарии → правый щелчок по «Пользователь» → «Показать в Finder/Проводнике»,
положить файл туда и дважды щелкнуть по нему в панели «Сценарии» (или File → Scripts → Other Script в новых версиях).
"""
import datetime as dt
import json
import re

from . import edits
from .common import AUTHOR

CTX = 14            # знаков окружения слева и справа для выбора нужного места


def items(findings, accepted_only=False):
    """findings — замечания отчета в порядке его таблицы (run.report_findings): № в скрипте = № в отчете."""
    out = []
    for n, f in enumerate(findings, 1):
        if f.get("status") == "rejected" or (accepted_only and f.get("status") != "accepted"):
            continue
        src, ops = edits.for_export(f)
        author = f.get("type") == AUTHOR
        short_fix = (not f.get("rule") and "edits" not in f and len(ops) == 1
                     and f.get("fix") == f.get("good") and src != f.get("bad"))
        if not ops:
            bad = (f.get("bad") or "").split(" … ")[0]
            pos = (f.get("src") or src).find(bad)
            if pos >= 0:
                bad = src[pos:pos + len(bad)]
            ops = [{"start": pos, "old": bad, "new": ""}]
        for op in reversed(ops):
            bad, good, i = op["old"], op["new"], op["start"]
            if not bad.strip() or bad.strip() in ("—", "-", "–"):
                continue
            pre, post = (src[max(0, i - CTX):i], src[i + len(bad):i + len(bad) + CTX]) if i >= 0 else ("", "")
            fix = not author and good not in ("", "—") and good != bad
            note = edits.explanation(f)
            out.append({"n": n, "page": int(f.get("page") or 0), "bad": bad, "good": good if fix else "",
                        "pre": pre, "post": post, "fix": fix, "note": note.strip()[:900],
                        "quote": src if fix and not short_fix else "", "marker": f.get("marker") or "",
                        "point": f.get("rule") == "list_end",
                        "sign": fix and edits.list_sign(f, src, ops),
                        "offset": len(src[:i].encode("utf-16-le")) // 2,
                        "status": f.get("status") or "new"})
    return out


def _ascii_js(text):
    """Все не-ASCII знаки → \\uXXXX (допустимо в строках и комментариях JS), чтобы ExtendScript прочитал файл
    в любой кодировке."""
    out = []
    for ch in text:
        o = ord(ch)
        if o < 128:
            out.append(ch)
        elif o <= 0xFFFF:
            out.append(f"\\u{o:04x}")
        else:                                          # вне BMP — суррогатная пара
            o -= 0x10000
            out.append(f"\\u{0xD800 + (o >> 10):04x}\\u{0xDC00 + (o & 0x3FF):04x}")
    return "".join(out)


TEMPLATE = r"""// Корректор — скрипт правок для Adobe InDesign (CS6 и новее)
// Документ: %(doc)s · задание № %(job)s · создан %(created)s
// Откройте макет в InDesign и запустите скрипт из панели «Сценарии». Все изменения отменяются одним Ctrl+Z.
#target indesign

var KORREKTOR = {
  doc: %(doc_js)s, job: %(job)s, created: %(created_js)s, service: %(service_js)s,
  items: %(items)s
};

function kNorm(s) { return String(s).replace(/[\s\u00a0\u2009\u202f\u200b\u00ad]+/g, " "); }

function kEscFind(s) { return String(s).replace(/\^/g, "^^"); }   // «^» — служебный знак поиска InDesign

function kScore(around, pre, bad, post, offsetInAround) {
  // сколько знаков окружения совпало: слева — с конца pre, справа — с начала post
  var left = kNorm(around.substr(0, offsetInAround)), right = kNorm(around.substr(offsetInAround + bad.length));
  var p = kNorm(pre), q = kNorm(post), sc = 0, i;
  for (i = 1; i <= Math.min(p.length, left.length); i++) { if (p.charAt(p.length - i) === left.charAt(left.length - i)) { sc++; } else { break; } }
  for (i = 0; i < Math.min(q.length, right.length); i++) { if (q.charAt(i) === right.charAt(i)) { sc++; } else { break; } }
  return sc;
}

function kCandidates(doc, text) {
  app.findTextPreferences = NothingEnum.nothing;
  app.changeTextPreferences = NothingEnum.nothing;
  var o = app.findChangeTextOptions;
  o.caseSensitive = true; o.wholeWord = false; o.includeFootnotes = true; o.includeMasterPages = false;
  o.includeHiddenLayers = false; o.includeLockedLayersForFind = false; o.includeLockedStoriesForFind = false;
  app.findTextPreferences.findWhat = kEscFind(text);
  var res = doc.findText();
  app.findTextPreferences = NothingEnum.nothing;
  return res;
}

function kPageOf(t) {
  try { var fr = t.parentTextFrames[0]; if (fr && fr.parentPage) { return fr.parentPage.documentOffset + 1; } } catch (e) {}
  return 0;
}

function kPick(doc, it, text) {
  // → нужное место (Text), null — не найдено, "ambiguous" — несколько равноценных мест
  var found = kCandidates(doc, text), best = null, bestScore = -1, ties = 0, i;
  if (!found || found.length === 0) { return null; }
  var need = Math.min(6, kNorm(it.pre).length + kNorm(it.post).length);
  for (i = 0; i < found.length; i++) {
    var t = found[i], st, from, to, around, sc;
    try {
      st = t.parentStory; from = Math.max(0, t.index - 40); to = Math.min(st.characters.length - 1, t.index + text.length + 40);
      around = st.characters.itemByRange(from, to).contents;
      if (typeof around !== "string") { around = around.join(""); }
      sc = kScore(around, it.pre, text, it.post, t.index - from);
    } catch (e) { sc = 0; }
    if (it.page && kPageOf(t) === it.page) { sc += 2; }          // та же физическая страница — небольшой приоритет
    if (sc > bestScore) { best = t; bestScore = sc; ties = 1; } else if (sc === bestScore) { ties++; }
  }
  if (found.length === 1) { return best; }                      // единственное вхождение в макете
  if (ties > 1 || bestScore < need) { return "ambiguous"; }
  return best;
}

function kCondition(doc, name, color) {
  var c = doc.conditions.itemByName(name);
  if (c.isValid) { return c; }
  return doc.conditions.add({name: name, indicatorColor: color, indicatorMethod: ConditionIndicatorMethod.USE_HIGHLIGHT});
}

function kSameStory(a, b) {
  return a === b || (a.id !== undefined && a.id === b.id);
}

function kHasMarker(t, marker) {
  if (!marker || !t.index) { return false; }
  try {
    var prefix = t.parentStory.characters.itemByRange(Math.max(0, t.index - marker.length - 16), t.index - 1).contents;
    if (typeof prefix !== "string") { prefix = prefix.join(""); }
    // «11.» и «См. пункт 1.» не указывают на первый пункт списка.
    prefix = prefix.split(/[\r\n]/).pop().replace(/^\s+|\s+$/g, "");
    return prefix === marker || (marker.length === 1 && prefix.slice(-2) === " " + marker);
  } catch (e) { return false; }
}

function kListText(text) {
  return kNorm(String(text).replace(/[\u00ad\u200b\u2060\ufeff]/g, "")).replace(/^ +| +$/g, "");
}

function kSigns(doc) {
  // Сами знаки находим в макете. Отступы и скрытые переносы меняют длину цитаты из PDF.
  var signs = [], span = 0, i, j, it, found, hit, prefix, chars, raw;
  for (i = 0; i < KORREKTOR.items.length; i++) {
    it = KORREKTOR.items[i];
    if (it.sign) { span = Math.max(span, 2 * it.quote.length + it.marker.length + 64); }
  }
  for (j = 0; j < 2; j++) {
    found = kCandidates(doc, j ? ";" : ".");
    for (i = 0; i < found.length; i++) {
      hit = found[i];
      if (!hit.index) { continue; }
      try {
        chars = hit.parentStory.characters;
        // Смотрим и за знак: точка может оказаться внутри номера, домена или многоточия.
        var follows = hit.index + 1 < chars.length;
        raw = chars.itemByRange(Math.max(0, hit.index - span), follows ? hit.index + 1 : hit.index).contents;
        if (typeof raw !== "string") { raw = raw.join(""); }
        var boundary = !follows || /\s$/.test(raw);
        if (follows) { raw = raw.slice(0, -1); }
        // Ссылка «См. раздел 1. ...» не является началом нумерованного пункта.
        raw = raw.replace(/[\r\n](?=\s*(?:\d{1,3}|[А-Яа-яЁё])[.)]\s)/g, " | ");
        prefix = kListText(raw).slice(0, -1);
        signs.push({hit: hit, completed: j === 1, prefix: prefix, boundary: boundary,
                    compact: raw.indexOf("\u202f") < 0 ? "" : kListText(raw.replace(/\u202f/g, "")).slice(0, -1)});
      } catch (e) { return null; }
    }
  }
  return signs;
}

function kPoint(signs, it) {
  var stem = kListText(it.quote).slice(0, -1), marked = null, plain = null, duplicate = false, completed = false;
  if (!signs || !stem) { return "ambiguous"; }
  var truncated = stem.split(" ").length >= 10, hasMarker = false, markedDone = false;
  var joined = stem.replace(/ /g, "");
  for (var i = 0; i < signs.length; i++) {
    var s = signs[i], prefix = s.prefix.slice(-stem.length) === stem ? s.prefix : s.compact;
    if (it.marker && s.prefix.indexOf(it.marker) >= 0) { hasMarker = true; }
    if (!s.boundary) { continue; }
    // Вместе со знаком мог измениться пробел у единицы измерения: «5л.» → «5 л;».
    // Учитываем только как запрет повторной замены, не как адрес новой правки.
    if (s.completed && s.prefix.replace(/ /g, "").slice(-joined.length) === joined) {
      completed = true;
      var compact = it.marker + joined, head = s.prefix.split("| ").pop();
      if (it.marker && (it.marker.length === 1 || head.indexOf(it.marker + " ") === 0) &&
          head.replace(/ /g, "").slice(-compact.length) === compact) { markedDone = true; }
    }
    if (prefix.slice(-stem.length) !== stem) { continue; }
    var before = prefix.slice(0, -stem.length), prev = before.replace(/ +$/, "");
    var suffix = (it.marker.length === 1 ? " " : "| ") + it.marker;
    var explicit = it.marker && (prev === it.marker || prev.slice(-suffix.length) === suffix);
    if (!explicit && before && before.slice(-1) !== " ") { continue; }
    // У длинного пункта цитата содержит лишь последние десять слов. Номер ищем
    // от начала пункта, иначе «11.» или «См. пункт 1.» совпадут с маркером «1.».
    var lead = before.split("| ").pop();
    if (it.marker && /^(?:\d{1,3}|[А-Яа-яЁё])[.)] /.test(lead)) { hasMarker = true; }
    if (truncated && it.marker && lead.indexOf(it.marker + " ") === 0 &&
        !/[.;|]/.test(lead.slice(it.marker.length))) { explicit = true; }
    if (s.completed) { completed = true; if (explicit) { markedDone = true; } continue; }
    if (explicit) {
      if (marked) { return "ambiguous"; }
      marked = s.hit;
    } else {
      if (plain) { duplicate = true; }
      plain = s.hit;
    }
  }
  // Повторный запуск не должен исправить оставшееся совпадение в обычном предложении.
  if (markedDone && marked) { return "ambiguous"; }
  if (marked) { return marked; }
  if (completed) { return "already"; }
  return duplicate || (plain && hasMarker) ? "ambiguous" : plain;
}

function kWholeQuote(t, it) {
  // «20мм» не должно менять «120мм» или «20ммоль» при обновлении исходника.
  try {
    var chars = t.parentStory.characters, end = t.index + it.quote.length;
    var raw = chars.itemByRange(Math.max(0, t.index - 1), Math.min(chars.length - 1, end)).contents;
    if (typeof raw !== "string") { raw = raw.join(""); }
    var pair = /[\wА-Яа-яЁё][\wА-Яа-яЁё]/;
    if (t.index && pair.test(raw.slice(0, 2))) { return false; }
    if (end < chars.length && (pair.test(raw.slice(-2)) || (it.point && !/\s$/.test(raw)))) { return false; }
    return true;
  } catch (e) { return false; }
}

function kTarget(doc, it) {
  var matches = kCandidates(doc, it.quote), q = null, i;
  if (!matches.length) { return null; }
  for (i = 0; i < matches.length; i++) {
    var t = matches[i];
    if ((matches.length > 1 || (it.point && it.marker)) && !kHasMarker(t, it.marker)) { continue; }
    if (q || String(t.contents) !== it.quote || !kWholeQuote(t, it)) { return "ambiguous"; }
    q = t;
  }
  if (!q) { return "ambiguous"; }
  // findText возвращает Text. Коллекция characters.itemByRange может дать массив contents.
  var hits = it.bad === it.quote ? [q] : kCandidates(doc, it.bad);
  for (i = 0; i < hits.length; i++) {
    var hit = hits[i];
    if (hit.index === q.index + it.offset && kSameStory(q.parentStory, hit.parentStory) &&
        String(hit.contents) === it.bad) { return hit; }
  }
  return "ambiguous";
}

function kNote(t, text) {
  try { var n = t.insertionPoints[0].notes.add(); n.texts[0].contents = text; return true; } catch (e) { return false; }
}

function kAnnotate(t, condition, note, log, head) {
  // Недоступное условие не мешает оставить заметку и не отменяет уже записанную правку.
  var marked = false;
  if (condition) {
    try { t.applyConditions([condition], false); marked = true; }
    catch (e) { log.push(head + ": не удалось отметить — " + e); }
  }
  if (note) {
    if (kNote(t, note)) { marked = true; }
    else { log.push(head + ": не удалось добавить заметку"); }
  }
  return marked;
}

function kAsk() {
  var d = app.dialogs.add({name: "Корректор: правки в макете", canCancel: true});
  var col = d.dialogColumns.add();
  col.staticTexts.add({staticLabel: "Задание № " + KORREKTOR.job + ": " + KORREKTOR.items.length + " мест"});
  var cFix = col.checkboxControls.add({staticLabel: "Вносить исправления в текст", checkedState: true});
  var cAcc = col.checkboxControls.add({staticLabel: "Только принятые корректором (✓)", checkedState: false});
  var cMark = col.checkboxControls.add({staticLabel: "Отмечать места условным текстом", checkedState: true});
  var cNote = col.checkboxControls.add({staticLabel: "Добавлять заметки с пояснениями", checkedState: true});
  var ok = d.show(), r = null;
  if (ok) { r = {fix: cFix.checkedState, accepted: cAcc.checkedState, mark: cMark.checkedState, note: cNote.checkedState}; }
  d.destroy();
  return r;
}

function kRun(opt) {
  var doc = app.activeDocument, log = [], cnt = {fixed: 0, marked: 0, already: 0, missing: 0, ambiguous: 0};
  // Разрешаем все адреса до записи: вторая цитата может включать текст первой правки.
  var pending = [], blocked = {}, edges = [], signs;
  var cFixed = opt.mark ? kCondition(doc, "Корректор: исправлено", UIColors.GRASS_GREEN) : null;
  var cCheck = opt.mark ? kCondition(doc, "Корректор: проверить", UIColors.YELLOW) : null;
  for (var i = 0; i < KORREKTOR.items.length; i++) {
    var it = KORREKTOR.items[i], head = "№ " + it.n + " (стр. " + it.page + ") «" + it.bad + "»";
    if (opt.accepted && it.status !== "accepted") { continue; }
    var t, allowFix = it.fix && opt.fix;
    if (it.sign) {
      if (signs === undefined) { signs = kSigns(doc); }
      t = kPoint(signs, it);
      if (t === "already") { cnt.already++; log.push(head + ": уже исправлено"); continue; }
    } else if (it.quote) {
      t = kTarget(doc, it);
      if (t === null && !it.point) {
        allowFix = false;
        t = kPick(doc, it, it.bad);
      }
    } else { t = kPick(doc, it, it.bad); }
    if (!allowFix || !t || t === "ambiguous") { blocked[it.n] = true; }
    if (t === "ambiguous") { cnt.ambiguous++; log.push(head + ": несколько похожих мест — не изменено. " + it.note); continue; }
    if (t === null) {
      var corrected = it.point && it.quote ? it.quote.slice(0, -1) + it.good : it.good;
      var g = it.fix ? kPick(doc, it, corrected) : null;
      if (g && g !== "ambiguous") { cnt.already++; log.push(head + ": уже исправлено"); }
      else { cnt.missing++; log.push(head + ": не найдено в макете"); }
      continue;
    }
    pending.push({it: it, head: head, range: t, start: t.index, story: t.parentStory});
  }

  // При реальном пересечении замен все операции обеих строк требуют ручной проверки.
  // Идем слева направо и храним самый дальний правый край каждой истории.
  // В одну длинную замену могут попасть несколько непересекающихся коротких.
  pending.sort(function (a, b) { return a.start - b.start; });
  var j, rec, edge;
  for (i = 0; i < pending.length; i++) {
    rec = pending[i];
    for (j = 0; j < edges.length; j++) {
      edge = edges[j];
      if (!kSameStory(edge.story, rec.story)) { continue; }
      if (rec.start < edge.start + edge.it.bad.length) {
        blocked[edge.it.n] = true;
        blocked[rec.it.n] = true;
        if (rec.start + rec.it.bad.length < edge.start + edge.it.bad.length) { rec = edge; }
      }
      break;
    }
    edges[j] = rec;
  }
  // Справа налево: до каждого адреса остается столько же символов, сколько в оригинале.
  for (i = pending.length - 1; i >= 0; i--) {
    rec = pending[i]; it = rec.it; head = rec.head; t = rec.range;
    if (!blocked[it.n]) {
      try {
        var start = rec.start, story = rec.story;
        if (t.index !== start || String(t.contents) !== it.bad || !kSameStory(story, t.parentStory)) {
          blocked[it.n] = true;
          cnt.ambiguous++; log.push(head + ": адрес изменился — не изменено"); continue;
        }
        t.contents = it.good;
      } catch (e) { cnt.missing++; log.push(head + ": ошибка замены — " + e); continue; }
      cnt.fixed++; log.push(head + " → «" + it.good + "»: исправлено");
      if (it.good.length > 0 && (cFixed || opt.note)) {
        try {
          var nt = story.characters.itemByRange(start, start + it.good.length - 1);
          kAnnotate(nt, cFixed, opt.note && ("Корректор, № " + it.n + ": было «" + it.bad + "». " + it.note), log, head);
        } catch (e2) { log.push(head + ": не удалось получить диапазон для отметки — " + e2); }
      }
    } else if (kAnnotate(t, cCheck, opt.note && ("Корректор, № " + it.n + ": " + it.note), log, head)) {
      cnt.marked++; log.push(head + ": отмечено для проверки");
    } else {
      log.push(head + ": оставлено без отметки. " + it.note);
    }
  }
  return {cnt: cnt, log: log};
}

function kWriteLog(res) {
  var name = "Корректор_задание_" + KORREKTOR.job + "_журнал.txt", folder;
  try { folder = app.activeDocument.filePath; } catch (e) { folder = Folder.desktop; }
  var f = new File(folder + "/" + name);
  f.encoding = "UTF-8"; f.lineFeed = "Windows";
  if (f.open("w")) {
    f.writeln("Корректор: правки в макете «" + app.activeDocument.name + "» по заданию № " + KORREKTOR.job + " (" + KORREKTOR.doc + ")");
    if (KORREKTOR.service) { f.writeln("Отчет: " + KORREKTOR.service); }
    for (var i = 0; i < res.log.length; i++) { f.writeln(res.log[i]); }
    f.close();
    return f.fsName;
  }
  return "";
}

function kMain() {
  if (app.documents.length === 0) { alert("Откройте макет в InDesign и запустите скрипт снова."); return; }
  var opt = kAsk();
  if (!opt) { return; }
  var res = null;
  app.doScript(function () { res = kRun(opt); }, ScriptLanguage.JAVASCRIPT, undefined, UndoModes.ENTIRE_SCRIPT, "Корректор: правки");
  var path = kWriteLog(res), c = res.cnt;
  alert("Корректор: готово.\nИсправлено: " + c.fixed + "\nОтмечено для проверки: " + c.marked +
        "\nУже было исправлено: " + c.already + "\nНе найдено: " + c.missing + "\nНеоднозначно (не изменено): " + c.ambiguous +
        (path ? "\n\nЖурнал: " + path : "") + "\n\nОтменить все изменения — Правка → Отменить (Ctrl+Z).");
}

if (typeof KORREKTOR_TEST === "undefined") { kMain(); }
"""


def build(findings, doc_name, job_id, service_url="", accepted_only=False):
    # имя документа попадает и в комментарий: убираем все, что может закончить строку комментария
    doc_name = re.sub(r"[\x00-\x1f\x7f\u0085\u2028\u2029]", " ", doc_name or "").replace("*/", "* /")[:200]
    data = items(findings, accepted_only)
    js = TEMPLATE % {
        "doc": doc_name, "job": int(job_id), "created": dt.datetime.now().strftime("%d.%m.%Y %H:%M"),
        "doc_js": json.dumps(doc_name, ensure_ascii=False), "created_js": json.dumps(dt.datetime.now().isoformat(timespec="minutes")),
        "service_js": json.dumps(service_url or "", ensure_ascii=False),
        "items": json.dumps(data, ensure_ascii=False, indent=0).replace("\n", "\n    "),
    }
    return _ascii_js(js), len(data)
