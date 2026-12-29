// Запуск из корня проекта с Playwright и Chromium. Используется временная БД без внешних интеграций.
const { chromium } = require('playwright');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const os = require('node:os');
const { randomUUID } = require('node:crypto');
const { spawn, execFileSync } = require('node:child_process');
const { once } = require('node:events');
const { setTimeout: delay } = require('node:timers/promises');

async function checkWidth(page) {
  for (const width of [320, 390, 768, 1360]) {
    await page.setViewportSize({ width, height: 920 });
    await page.evaluate(() => document.fonts.ready);
    const widths = await page.evaluate(() => [document.documentElement, document.querySelector('#upload .grid')]
      .map(e => [e.scrollWidth, e.clientWidth]));
    for (const [scroll, visible] of widths) assert(scroll <= visible, 'Горизонтальная прокрутка при ' + width);
  }
}

async function testUpload(page, pdf) {
  await page.click('#upmore summary');
  await page.fill('[name=author]', 'Автор проверки');
  await page.setInputFiles('#fileinput', {name: 'не документ.txt', mimeType: 'text/plain', buffer: Buffer.from('текст')});
  assert(await page.isDisabled('#upbtn'));
  await page.setInputFiles('#fileinput', pdf);
  assert.equal(await page.locator('#filelist li').count(), 1);
  await checkWidth(page);
  await Promise.all([page.waitForURL(/\/job\/\d+$/), page.click('#upbtn')]);
  const rows = page.locator('#findings tr[data-id]');
  await rows.first().waitFor({timeout: 45000});
  const count = await rows.count();
  assert(count >= 2);
  await rows.nth(0).locator('[data-act=rejected]').click();
  await page.waitForSelector('#findings tr[data-status=rejected]');
  await rows.nth(1).locator('[data-act=edit]').click();
  await page.fill('#e-note', 'Исправлена опечатка в тексте каталога.');
  await page.click('#e-save');
  await page.waitForSelector('#findings tr[data-status=accepted]');
  const forms = await page.locator('form[action$="/restart"], form[action$="/delete"]').evaluateAll(
    nodes => nodes.map(n => Object.fromEntries(new FormData(n))));
  assert.equal(forms.length, 2);
  for (const form of forms) {
    assert.equal(form.revision, '2');
    assert.equal(form.stage, 'pending');
  }
  const [report] = await Promise.all([
    page.waitForResponse(r => r.url().endsWith('/rebuild')).then(r => r.json()), page.waitForEvent('load'), page.click('#rebuild')
  ]);
  assert(report.ok && report.passed === 25 && report.count === count - 1);
  assert.equal(await rows.nth(0).getAttribute('data-status'), 'rejected');
  assert.match(await rows.nth(1).locator('.f-note').textContent(), /Исправлена опечатка/);
  for (const file of ['zip', 'file/docx', 'file/source']) {
    const r = await page.request.get(page.url() + '/' + file);
    assert(r.ok(), file);
    const bytes = await r.body();
    if (file === 'file/source') assert(bytes.equals(fs.readFileSync(pdf)));
    else assert.equal(bytes.subarray(0, 2).toString(), 'PK');
  }
}

async function testDashboards(page, base) {
  await page.goto(base + '/analytics');
  await page.waitForSelector('#ex-table tbody tr');
  const types = page.locator('#c-types');
  await types.locator('[data-view=table]').click();
  await types.locator('.ch-table td').first().waitFor();
  const [file] = await Promise.all([page.waitForEvent('download'), types.locator('[data-act=csv]').click()]);
  assert.match(file.suggestedFilename(), /\.csv$/);
  const content = fs.readFileSync(await file.path(), 'utf8');
  assert(content.includes(';') && content.split('\n').length > 1);
  await types.locator('[data-view=chart]').click();
  assert(await types.locator('canvas').isVisible());
  await page.goto(base + '/trends');
  await page.waitForSelector('#c-t-calendar [data-d]');
  assert.equal(await page.locator('#c-t-weekhour tbody tr').count(), 7);
}

async function testSettings(page, base) {
  await page.goto(base + '/settings');
  for (const [query, target] of [['нет такого раздела 447644', null], ['резервные копии', 'Резервные копии'],
                                   ['справочник продукции', 'Справочник продукции'], ['', 'Проверить вход LDAP']]) {
    await page.fill('#s-search', query);
    const titles = await page.locator('.setting:visible .title').allTextContents();
    if (target) assert(titles.some(s => s.includes(target)), target);
    else assert.equal(titles.length, 0);
  }
  // Настройка из аналитики изменилась после открытия формы администратора.
  const quotes = page.locator('#sform [name=typo_quotes]');
  const inch = page.locator('#sform [name=typo_inch]');
  assert(await quotes.isChecked() && await inch.isChecked());
  const response = await page.request.post(base + '/settings/apply', {
    headers: {Origin: base}, data: {key: 'typo_quotes', value: false}
  });
  assert(response.ok());
  await page.locator('#set-typo_inch .switch').click();
  await Promise.all([page.waitForURL(base + '/settings?saved=1'), page.click('#sform .savebar button')]);
  assert(!await quotes.isChecked() && !await inch.isChecked());
  assert(await page.locator('#sform [name=auth_required]').isChecked());
}

async function main() {
  const cwd = path.resolve(__dirname, '../..');
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), 'korrektor-ui-'));
  const python = process.env.PYTHON || 'python3';
  const password = randomUUID();
  const env = {PATH: process.env.PATH, HOME: dir, TMPDIR: dir, PYTHONDONTWRITEBYTECODE: '1',
    KORREKTOR_DATA: path.join(dir, 'data'), KORREKTOR_ADMIN_PASSWORD: password, KORREKTOR_SECRET: randomUUID()};
  const pdf = path.join(dir, 'Проверка каталога.pdf');
  const errors = [];
  let server, browser, log = '';
  try {
    execFileSync(python, ['-c', 'import sys; sys.path.insert(0,"tests"); from conftest import make_pdf; make_pdf(sys.argv[1])',
      pdf], {cwd, env});
    execFileSync(python, ['-c', 'from app import core; core.save_settings(dict(mode="rules", ai_provider="none", ' +
      'hunspell_enabled=False, lt_enabled=False))'], {cwd, env});
    server = spawn(python, ['-m', 'uvicorn', 'app.main:app', '--host', '127.0.0.1', '--port', '0'], {cwd, env});
    for (const stream of [server.stdout, server.stderr]) stream.on('data', buf => {log += buf;});
    const origin = /http:\/\/127\.0\.0\.1:\d+/;
    for (let i = 0; i < 200 && !origin.test(log) && server.exitCode === null; i++) await delay(100);
    const base = log.match(origin)?.[0];
    assert(base, log.slice(-500));
    browser = await chromium.launch({headless: true});
    const page = await browser.newPage({locale: 'ru-RU', serviceWorkers: 'block'});
    page.setDefaultTimeout(15000);
    await page.route('**/*', route => {
      const u = new URL(route.request().url());
      if (u.origin === base || u.protocol === 'data:') return route.continue();
      errors.push(u.origin);
      return route.abort();
    });
    page.on('pageerror', error => errors.push(error.message));
    page.on('response', r => {if (r.status() >= 400) errors.push([r.status(), r.url()]);});
    await page.goto(base + '/');
    await page.fill('input[name=login]', 'admin');
    await page.fill('input[name=password]', password);
    await Promise.all([page.waitForURL(base + '/'), page.click('form[action="/login"] button')]);
    await checkWidth(page);
    await testSettings(page, base);
    await page.goto(base + '/');
    await testUpload(page, pdf);
    await testDashboards(page, base);
    await page.goto(base + '/');
    await checkWidth(page);
    assert.deepEqual(errors, []);
    console.log('Chromium OK: вход, настройки, вёрстка, загрузка, разбор, экспорт, аналитика и тренды');
  } finally {
    if (browser) await browser.close();
    if (server && server.exitCode === null && !server.signalCode) {
      const stopped = once(server, 'exit');
      server.kill('SIGTERM');
      const timer = setTimeout(() => server.kill('SIGKILL'), 8000);
      await stopped;
      clearTimeout(timer);
    }
    fs.rmSync(dir, {recursive: true, force: true});
  }
}
main().catch(err => {console.error(err); process.exitCode = 1;});
