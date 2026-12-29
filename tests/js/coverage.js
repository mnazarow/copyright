// Запуск из корня. Каждый сценарий получает чистый документ Chromium и изолированные ответы API.
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');
const { chromium } = require('playwright');
const { createCoverageMap } = require('istanbul-lib-coverage');
const { createInstrumenter } = require('istanbul-lib-instrument');
const { createContext } = require('istanbul-lib-report');
const reports = require('istanbul-reports');

const sources = {}, coverageMap = createCoverageMap({});
function instrument(file, source) {
  const name = path.resolve(file);
  sources[name] = source;
  const instrumenter = createInstrumenter({compact: false});
  const code = instrumenter.instrumentSync(source, name);
  coverageMap.addFileCoverage(instrumenter.lastFileCoverage());
  return code;
}

const read = file => fs.readFileSync(file, 'utf8');
const scripts = fs.readdirSync('app/static/js').filter(f => f.endsWith('.js')).map(f => {
  const file = 'app/static/js/' + f;
  return instrument(file, read(file));
});
// Директива препроцессора ExtendScript не является JavaScript.
const jsx = execFileSync(process.env.PYTHON || 'python3', ['-c',
  'from app.pipeline.indesign import build; print(build([], "Каталог.pdf", 7)[0])'], {encoding: 'utf8'});
const indesign = instrument('app/pipeline/indesign.jsx', jsx.replace(/^#target indesign$/m, ''));
const templates = {};
for (const filename of fs.readdirSync('app/templates').filter(f => f.endsWith('.html'))) {
  const file = 'app/templates/' + filename;
  const html = read(file).replace(/{{\s*u\|tojson\s*}}/g, '{"login":"Иван"}').replace(/{{[^}]+}}/g, '7');
  const inline = Array.from(html.matchAll(/<script\s*>([\s\S]*?)<\/script>/gi), m => m[1]);
  const handlers = Array.from(html.matchAll(/\son\w+\s*=\s*(["'])(.*?)\1/gis), m => 'function(){' + m[2] + '}');
  if (inline.length || handlers.length) {
    const code = inline.join('\n') + '\nvar handlers = [\n' + handlers.join(',\n') + '\n];';
    templates[filename] = instrument(file + '.js', code);
  }
}

async function run() {
  require('./jsx_cases')(indesign, coverageMap);
  const browser = await chromium.launch();
  try {
    for (const file of ['app_cases', 'chart_cases', 'template_cases']) {
      for (const scenario of require('./' + file)) {
        const page = await browser.newPage();
        const errors = [];
        page.on('pageerror', e => errors.push(e.message));
        await page.route('**/*', r => r.fulfill({contentType: 'text/html', body: '<!doctype html><body></body>'}));
        await page.goto('https://ui.test/');
        const bundle = file === 'template_cases' ? [] : scripts;
        const code = [read('tests/js/runtime.js'), scenario.setup ? '(' + scenario.setup.toString() + ')();' : '', ...bundle, 'return (' + scenario.toString() + ')();'].join('\n');
        try {
          await page.evaluate(({code, templates}) => new Function('templates', code)(templates), {code, templates});
          coverageMap.merge(await page.evaluate(() => window.__coverage__));
          assert.deepEqual(errors, []);
          console.log('OK', scenario.name);
        } catch (err) {
          console.error('Ошибка сценария', scenario.name);
          throw err;
        } finally { await page.close(); }
      }
    }
  } finally { await browser.close(); }
}

function report() {
  const dir = process.env.JS_COVERAGE_DIR || 'coverage-js';
  const context = createContext({dir, coverageMap, sourceFinder: file => sources[file]});
  for (const format of ['text', 'json', 'html']) reports.create(format).execute(context);
  for (const key of ['lines', 'functions', 'branches', 'statements']) {
    const {covered, total} = coverageMap.getCoverageSummary()[key];
    console.log(key, covered, '/', total);
    if (!total || covered !== total) process.exitCode = 1;
  }
}

run().catch(err => {console.error(err); process.exitCode = 1;}).finally(report);
