// Подменяем границы браузера (навигация, таймеры, сеть) для воспроизводимых проверок редких сбоев.
function eq(actual, expected) {
  if (JSON.stringify(actual) !== JSON.stringify(expected))
    throw Error('Получено ' + JSON.stringify(actual) + ', ожидалось ' + JSON.stringify(expected));
}
function check(condition, text) { if (!condition) throw Error(text || 'Условие не выполнено'); }
const body = document.body;
const location = {href: '/', hash: '', search: '', pathname: '/', reloads: 0, reload() { this.reloads++; }};
const history = {replaceState(a, b, url) {location.href = url;}};
const timers = [], notices = [], prompts = [], requests = [], downloads = [];
function setTimeout(fn, time) { const t = {fn, time}; timers.push(t); return t; }
function clearTimeout(t) { if (timers.includes(t)) timers.splice(timers.indexOf(t), 1); }
async function advance(time) {
  const pos = timers.findIndex(t => t.time === time);
  check(pos >= 0, 'Нет таймера ' + time);
  await timers.splice(pos, 1)[0].fn();
  await settle();
}
const settle = () => new Promise(resolve => window.setTimeout(resolve, 0));
const alert = msg => notices.push(msg);
let confirmed = true, answer = null;
function prompt(msg, value) { prompts.push([msg, value]); return answer; }
function confirm() { return confirmed; }
window.prompt = prompt;
const navigator = {};
const clickLink = HTMLAnchorElement.prototype.click;
HTMLAnchorElement.prototype.click = function () { if (this.download) downloads.push(this.download); else clickLink.call(this); };
function fire(el, event) {
  el.dispatchEvent(new Event(event, {bubbles: true, cancelable: true}));
}
function fill(el, value) { el.value = value; fire(el, 'input'); }
let reply, xhr;
function respond(data, status = 200) {
  reply = async () => ({
    status, statusText: 'HTTP-' + status, ok: status >= 200 && status < 300,
    async json() { if (data === undefined) throw Error('не JSON'); return data; }
  });
}
function offline() { reply = async () => { throw Error('offline'); }; }
async function fetch(url, opts = {}) {
  requests.push({url, body: typeof opts.body === 'string' ? JSON.parse(opts.body) : opts.body});
  return reply(url, opts);
}
class XMLHttpRequest {
  constructor() { xhr = this; this.upload = {}; }
  open(method, url) { eq([method, url], ['POST', '/upload']); }
  send(data) { check(data instanceof FormData); }
}

const charts = [], plugins = {};
class Chart {
  static defaults = {font: {}, animation: {}, plugins: {legend: {labels: {}}, tooltip: {}}, elements: {bar:{}, line:{}, point:{}}};
  static register(p) { plugins[p.id] = p; }
  constructor(canvas, cfg) {
    check(canvas instanceof HTMLCanvasElement);
    this.ctx = canvas.getContext('2d');
    Object.assign(this, cfg);
    charts.push(this);
  }
  update(mode) { eq(mode, 'none'); this.updated = true; }
  destroy() { this.destroyed = true; }
  toBase64Image(type) { eq(type, 'image/png'); return 'data:image/png;base64,AA=='; }
}
