// Проверка ExtendScript из app.pipeline.indesign.build в той же модели документа, что и в pytest.
const assert = require('node:assert/strict');
const vm = require('node:vm');
const createModel = require('./indesign_mock');

function edit(bad, good, extra = {}) {
  return {bad, good, page: 1, note: 'Пояснение', status: 'accepted', pre: '', post: '', quote: '',
    offset: 0, sign: false, marker: '', point: false, fix: Boolean(good), ...extra};
}

function point(quote, marker = '•') {
  return edit('.', ';', {quote, sign: true, marker, point: true, offset: quote.length - 1});
}

module.exports = (indesign, coverageMap) => {
  const program = new vm.Script(indesign, {filename: 'indesign.jsx'});
  // Настоящая точка входа при пустом списке правок и несохранённом документе.
  const empty = createModel({stories: []});
  program.runInNewContext(empty.ctx);
  assert.match(empty.out.alerts[0], /Исправлено: 0/);
  assert.match(empty.out.alerts[0], /журнал.txt/);
  coverageMap.merge(empty.ctx.__coverage__);

  // В остальных сценариях данные документа задаём после загрузки программы.
  function scenario(texts, items, verify, options) {
    const model = createModel({stories: texts.map(t => typeof t === 'string' ? {text: t} : t), options});
    const {ctx} = model;
    ctx.KORREKTOR_TEST = true;
    program.runInNewContext(ctx);
    ctx.KORREKTOR.items = items.map((row, i) => ({n: i + 1, ...row}));
    try {
      verify(model, () => model.stories.map(s => s.text));
    } finally {
      coverageMap.merge(ctx.__coverage__);
    }
  }

  scenario(['Открыто'], [edit('Открыто', 'Закрыто')], ({ctx, out}, text) => {
    ctx.app.documents.length = 0;
    ctx.kMain();
    assert.match(out.alerts[0], /Откройте макет/);
    ctx.app.documents.length = 1;
    const dialog = ctx.app.dialogs.add();
    dialog.show = () => false;
    ctx.app.dialogs.add = () => dialog;
    ctx.kMain();
    assert.deepEqual(text(), ['Открыто']);
    assert.equal(out.alerts.length, 1);
    assert.equal(out.log, '');
  });

  scenario(['SPL^2 — 12мм, поз. 1', 'Нужна сверка'], [
    edit('SPL^2', 'SPL²', {quote: 'SPL^2'}), edit('12мм', '12 мм', {quote: '12мм, поз. 1'}),
    edit('сверка', '', {fix: false}), edit('нет текста', ''), edit('1', 'два', {status: 'new'})
  ], ({ctx, doc, out}, text) => {
    Object.defineProperty(doc, 'filePath', {value: '/catalog'});
    ctx.KORREKTOR.service = 'https://korrektor.test/job/7';
    ctx.kMain();
    assert.deepEqual(text(), ['SPL² — 12 мм, поз. 1', 'Нужна сверка']);
    assert.equal(out.conditions.length, 3);
    assert.equal(out.notes.length, 3);
    assert.match(out.log, /Отчет: https:.*job\/7/);
    assert.match(out.log, /не найдено в макете/);
    assert.match(out.alerts[0], /Журнал: \/catalog\//);
    assert.match(out.alerts[0], /Исправлено: 2/);
    // Повторный запуск использует прежние условия, уже исправленные места не меняет.
    ctx.kMain();
    assert.match(out.alerts[1], /Уже было исправлено: 2/);
    assert.match(out.alerts[1], /Исправлено: 0/);
  }, [true, true]);

  scenario([{text: 'масса 70 кг, масса 70 л, объем 70 л', pageBreaks: [13]}], [
    edit('70', '75', {pre: 'масса ', post: ' л', page: 2}),
    edit('объем', 'объём', {pre: 'слово ', page: 0, status: 'new'})
  ], ({ctx, out}, text) => {
    ctx.File = function () { this.open = () => false; };
    ctx.kMain();
    assert.deepEqual(text(), ['масса 70 кг, масса 75 л, объём 70 л']);
    assert.equal(out.log, '');
    assert.doesNotMatch(out.alerts[0], /Журнал:/);
    assert.deepEqual(out.conditions, []);
    assert.deepEqual(out.notes, []);
  }, [true, false, false, false]);

  scenario(['слово слово', 'старый', 'иные 50л', 'прежний'], [
    edit('слово', 'другое'),
    edit('неверно', 'слово'),
    edit('50л', '50 л', {quote: 'Масса 50л.'}),
    edit('прежний', 'новый', {quote: 'прежний', offset: 1}),
    edit('старый', 'новый', {quote: 'старый', n: 4})
  ], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['слово слово', 'старый', 'иные 50л', 'прежний']);
    assert.match(out.alerts[0], /Неоднозначно \(не изменено\): 2/);
    assert.match(out.alerts[0], /Не найдено: 1/);
    assert.deepEqual(out.conditions.map(c => c.text).sort(), ['50л', 'старый']);
  });

  scenario(['Насос 20кг.'], [edit('20кг', '20 кг'), edit('20', '22')], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['Насос 20кг.']);
    assert.equal(out.notes.length, 2);
    assert.ok(out.conditions.every(c => c.name === 'Корректор: проверить'));
  });

  for (const original of ['120мм', '20ммоль', 'A20мм', '20мм2', '20мм.']) {
    scenario([original], [edit('20мм', '20 мм', {quote:'20мм'})], ({ctx}, text) => {
      ctx.kMain();
      assert.deepEqual(text(), [original === '20мм.' ? '20 мм.' : original]);
    });
  }
  scenario(['1. Код 5.6.'], [edit('Код 5.', 'Марка 5;', {quote:'Код 5.', marker:'1.', point:true})], ({ctx}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['1. Код 5.6.']);
  });
  scenario(['Размер 20мм.'], [edit('20мм', '20 мм', {quote:'20мм'})], ({ctx, stories, out}, text) => {
    stories[0].characters.itemByRange = () => { throw new Error('нельзя проверить соседние символы'); };
    ctx.kMain();
    assert.deepEqual(text(), ['Размер 20мм.']);
    assert.match(out.log, /несколько похожих мест/);
  });

  scenario(['Насос 20кг. Бак 10л.'], [
    edit('Насос 20кг', 'Помпа 30 кг'), edit('асос', 'осос'), edit('20кг', '20 кг'), edit('10л', '10 л')
  ], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['Насос 20кг. Бак 10 л.']);
    assert.equal(out.conditions.filter(c => c.name === 'Корректор: проверить').length, 3);
  });

  scenario(['A. A.', 'A. A.'], [
    edit('A.', 'A;', {quote: 'A.', marker: ''})
  ], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['A. A.', 'A. A.']);
    assert.match(out.log, /несколько похожих мест/);
  });

  scenario(['См. пункт 1. Бак.\r11. Крышка.\r1. Слив.'], [
    ...['Бак.', 'Крышка.', 'Слив.'].map(quote =>
      edit(quote, 'Новый текст;', {quote, marker: '1.', point: true}))
  ], ({ctx}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['См. пункт 1. Бак.\r11. Крышка.\r1. Новый текст;']);
  });

  scenario(['См. A. • A. • B. • B.', 'Все 3м.'], [
    edit('A.', 'A;', {quote: 'A.', marker: '•'}),
    edit('B.', 'B;', {quote: 'B.', marker: '•'}),
    edit('3м', '3 м', {quote: 'Все 3м.', offset: 4})
  ], ({ctx, stories, out}, text) => {
    // Некоторые версии InDesign возвращают массив в contents коллекции characters.
    const range = stories[0].characters.itemByRange;
    stories[0].characters.itemByRange = (a, b) => ({contents: [...range(a, b).contents]});
    ctx.kMain();
    assert.deepEqual(text(), ['См. A. • A; • B. • B.', 'Все 3 м.']);
    assert.match(out.log, /несколько похожих мест/);
  }, [true, false, false, false]);

  const signCases = [
    // Обычный текст, автоматическая нумерация, повторные запуски, скрытые символы.
    ['. Установить бак.\r• Установить бак.', 'Установить бак.', '. Установить бак.\r• Установить бак;'],
    ['Проверить кабель.', 'Проверить кабель.', 'Проверить кабель;'],
    ['Проверить. Проверить.', 'Проверить.', null],
    ['• Разметить. • Разметить.', 'Разметить.', null],
    ['• Разметить; • Разметить.', 'Разметить.', null],
    ['• Слить; Слить.', 'Слить.', 'already'],
    ['Слить;', 'Слить.', 'already'],
    ['• Залить 5 л;', 'Залить 5л.', 'already'],
    ['• Залить 5 л;\r• Снять крышку;\r• Залить 5л.', 'Залить 5л.', null],
    ['11. Залить 5 л;\r1. Залить 5л.', 'Залить 5л.', '11. Залить 5 л;\r1. Залить 5л;', '1.'],
    ['• Проверить  бак. • Запустить.', 'Запустить.', '• Проверить  бак. • Запустить;'],
    ['• Подклю\u00adчить. Завершить.', 'Подключить.', '• Подклю\u00adчить; Завершить.'],
    ['• Уровень 12\u202fмм.', 'Уровень 12мм.', '• Уровень 12\u202fмм;'],
    ['Первое.\r2) Второе.', 'Второе.', 'Первое.\r2) Второе;', '2)'],
    ['• Предыдущий. Далее текст.', 'текст.', null],
    ['Предмет.', 'мет.', 'missing'],
    ['• Код 5.6.', 'Код 5.', 'missing'],
    ...['11.', '2.', 'См. пункт 1.'].map(marker => [
      marker + ' Монтировать на заводе при температуре воздуха не ниже нуля градусов Цельсия.',
      'на заводе при температуре воздуха не ниже нуля градусов Цельсия.', null, '1.']),
    ['• Проверить...\rПроверить.', 'Проверить.', null],
    ['• Монтировать на заводе при температуре воздуха не ниже нуля градусов Цельсия.',
      'на заводе при температуре воздуха не ниже нуля градусов Цельсия.',
      '• Монтировать на заводе при температуре воздуха не ниже нуля градусов Цельсия;'],
    ['Выполнено.', '.', null]
  ];
  for (const [original, quote, expected, marker] of signCases) {
    scenario([original], [point(quote, marker)], ({ctx, out}, text) => {
      ctx.kMain();
      if (!expected) assert.match(out.log, /несколько похожих мест/);
      else if (expected === 'already') assert.match(out.log, /уже исправлено/);
      else if (expected === 'missing') assert.match(out.log, /не найдено/);
      else {
        assert.deepEqual(text(), [expected]);
        assert.match(out.alerts[0], /Исправлено: 1/);
        return;
      }
      assert.deepEqual(text(), [original]);
    });
  }

  scenario(['• Один. • Два.', 'Три;'], [
    point('Один.'), point('Два.'), edit('.', ';', {quote: 'Три.', point: true, offset: 3})
  ], ({ctx, stories, out}, text) => {
    const getRange = stories[0].characters.itemByRange;
    stories[0].characters.itemByRange = (a, b) => ({contents: getRange(a, b).contents.split('')});
    ctx.kMain();
    assert.deepEqual(text(), ['• Один; • Два;', 'Три;']);
    assert.match(out.alerts[0], /Уже было исправлено: 1/);
  }, [true, false, false, false]);

  scenario(['• Монтировать.'], [point('Монтировать.')], ({ctx, stories, out}, text) => {
    stories[0].characters.itemByRange = () => { throw new Error('история недоступна'); };
    ctx.kMain();
    assert.deepEqual(text(), ['• Монтировать.']);
    assert.match(out.log, /несколько похожих мест/);
    assert.equal(ctx.kHasMarker({index: 0}, '•'), false);
    assert.equal(ctx.kHasMarker({index: 5, parentStory: stories[0]}, '•'), false);
    assert.equal(ctx.kPageOf({parentTextFrames: []}), 0);
    assert.equal(ctx.kPageOf({}), 0);
    assert.equal(ctx.kNote({}, 'Пропуск'), false);
    assert.equal(ctx.kSameStory({id: 2}, {id: 2}), true);
    assert.equal(ctx.kSameStory({id: 2}, {id: 3}), false);
  });

  scenario(['A x B C x D'], [edit('x', 'y', {pre: 'A ', post: ' B'})], ({ctx, out, stories}, text) => {
    const range = stories[0].characters.itemByRange;
    let calls = 0;
    stories[0].characters.itemByRange = (a, b) => {
      if (++calls === 2) throw new Error('недоступный диапазон');
      return {contents: range(a, b).contents.split('')};
    };
    ctx.kMain();
    assert.deepEqual(text(), ['A y B C x D']);
    assert.match(out.log, /исправлено/);
  }, [true, false, false, false]);

  scenario(['Слово'], [edit('Слово', 'Термин')], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['Слово']);
    assert.equal(out.notes.length, 1);
    assert.match(out.log, /отмечено для проверки/);
  }, [false, false, true, true]);

  scenario(['A B C D'], [
    edit('A', 'a'), edit('B', 'b'), edit('C', ''), edit('D', '', {fix: true})
  ], ({ctx, doc, out}, text) => {
    const find = doc.findText;
    doc.findText = () => {
      const hits = find();
      for (const hit of hits) {
        if (hit.contents === 'A') Object.defineProperty(hit, 'contents', {value: 'другой текст'});
        if (hit.contents === 'B') Object.defineProperty(hit, 'contents', {
          get: () => 'B', set: () => { throw new Error('заблокировано'); }
        });
        if (hit.contents === 'C') hit.applyConditions = () => { throw new Error('нет прав'); };
      }
      return hits;
    };
    ctx.kMain();
    assert.deepEqual(text(), ['A B C ']);
    assert.match(out.log, /адрес изменился/);
    assert.match(out.log, /ошибка замены/);
    assert.match(out.log, /не удалось отметить/);
  });

  scenario(['• Проверьте. Проверьте.'], [
    edit('Проверьте.', 'Проверьте;', {quote: 'Проверьте.', marker: '•'})
  ], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['• Проверьте; Проверьте.']);
    assert.equal(out.notes.length, 1);
  });

  scenario(['Данные'], [edit('Данные', '')], ({ctx, out}, text) => {
    ctx.kMain();
    assert.deepEqual(text(), ['Данные']);
    assert.deepEqual(out.conditions, []);
    assert.deepEqual(out.notes, []);
    assert.match(out.alerts[0], /Отмечено для проверки: 0/);
    assert.match(out.log, /без отметки/);
  }, [false, false, false, false]);

  scenario(['Диапозон'], [edit('Диапозон', 'Диапазон', {quote: 'Диапозон'})], ({ctx, stories, out}, text) => {
    const getRange = stories[0].characters.itemByRange;
    stories[0].characters.itemByRange = (a, b) => {
      const target = getRange(a, b);
      target.applyConditions = () => { throw new Error('слой защищён'); };
      return target;
    };
    ctx.kMain();
    assert.deepEqual(text(), ['Диапазон']);
    assert.equal(out.notes.length, 1);
    assert.match(out.alerts[0], /Исправлено: 1/);
    assert.match(out.alerts[0], /Не найдено: 0/);
    assert.match(out.log, /не удалось отметить/);
    assert.doesNotMatch(out.log, /ошибка замены/);
  });
  scenario(['А Б'], [edit('А', 'а', {quote: 'А'}), edit('Б', '')], ({ctx, doc, out, stories}, text) => {
    // Макет разрешает замену, но не выдаёт новый диапазон и запрещает заметки.
    const originalRange = stories[0].characters.itemByRange;
    stories[0].characters.itemByRange = (a, b) => {
      if (text()[0] === 'А Б') return originalRange(a, b);
      throw new Error('диапазон недоступен');
    };
    const find = doc.findText;
    doc.findText = () => {
      const hits = find();
      for (const hit of hits) Object.defineProperty(hit, 'insertionPoints', {value: []});
      return hits;
    };
    ctx.kMain();
    assert.deepEqual(text(), ['а Б']);
    assert.match(out.alerts[0], /Исправлено: 1/);
    assert.match(out.alerts[0], /Отмечено для проверки: 0/);
    assert.match(out.log, /не удалось добавить заметку/);
    assert.match(out.log, /не удалось получить диапазон/);
  }, [true, false, false, true]);
  console.log('OK InDesign');
};
