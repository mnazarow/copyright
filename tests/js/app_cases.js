async function upload() {
  const input = $('#fileinput'), drop = $('#drop'), button = $('#upbtn');
  let clicks = 0;
  input.onclick = e => { clicks++; e.preventDefault(); };
  drop.click();
  eq(clicks, 1);
  const files = new DataTransfer();
  files.items.add(new File([''], 'bad.txt'));
  input.files = files.files;
  fire(input, 'change');
  check(button.disabled);
  files.items.add(new File(['1'], '<doc>.PDF'));
  input.files = files.files;
  fire(input, 'change');
  eq($('#filelist span').textContent, '<doc>.PDF');
  fire(drop, 'dragover');
  check(drop.classList.contains('over'));
  drop.dispatchEvent(new DragEvent('drop', {dataTransfer: files}));
  eq(input.files.length, 2);
  check(!drop.classList.contains('over') && $('#uphint').textContent.includes('пакет'));
  const a = $('#author');
  fire(a, 'invalid');
  check($('#upmore').open && $('#upmore-changed').hidden);
  fill(a, 'Автор');
  check(!$('#upmore-changed').hidden);
  fire($('#upform'), 'submit');
  xhr.upload.onprogress({lengthComputable: false});
  xhr.upload.onprogress({lengthComputable: true, loaded: 1, total: 2});
  eq($('#upprog i').style.width, '50%');
  xhr.onerror();
  check(!button.disabled && $('#uphint').textContent.includes('Нет связи'));
  for (const [status, text, expected] of [[413, 'large', 'слишком'], [413, '{"error":"файл"}', 'файл'],
      [400, '{"detail":"данные"}', 'данные'], [500, '{}', '{}']]) {
    Object.assign(xhr, {status, responseText: text});
    xhr.onload();
    check($('#uphint').textContent.includes(expected) && !button.disabled);
  }
  Object.assign(xhr, {status: 200, responseURL: '/job/3'});
  xhr.onload();
  eq(location.href, '/job/3');
  const theme = $('#theme-tg');
  theme.click();
  eq(localStorage.getItem('korrektor-theme'), 'dark');
}
upload.setup = function () {
  body.innerHTML = '<button id="theme-tg"></button><form id="upform"><div id="drop"><input id="fileinput" type="file" multiple></div>'
    + '<ul id="filelist"></ul><button id="upbtn"></button><i id="uphint"></i><div id="upprog"><i></i></div>'
    + '<details id="upmore"><select></select><select><option selected>one</option></select><select><option>two</option></select>'
    + '<input id="author" required><span id="upmore-changed"></span></details></form>';
};

async function jobs() {
  $('#theme-tg').click();
  eq(localStorage.getItem('korrektor-theme'), null);
  pollJobsTable();
  body.innerHTML = '<table id="jobs-table"><tr data-job="7" data-status="running"><td class="js-status"></td></tr></table>';
  offline();
  pollJobsTable();
  await advance(2500);
  respond({status: 'running', progress: 0.33});
  await advance(2500);
  check($('.js-status').textContent.includes('33%'));
  respond({status: 'running', progress: 0.7, step: 'Перевод "a"'});
  await advance(2500);
  eq($('.js-status span').title, 'Перевод "a"');
  for (const status of ['failed', 'done']) {
    respond({status});
    await advance(2500);
    pollJobsTable(true);
  }
  eq(location.reloads, 3);
}
jobs.setup = function () {
  localStorage.setItem('korrektor-theme', 'light');
  body.innerHTML = '<button id="theme-tg"></button><form id="upform"><div id="drop"></div><input id="fileinput"></form>';
};

async function logPolling() {
  body.innerHTML = '<div id="running"></div><div id="run-info"></div><i id="bar"></i><b id="step"></b>';
  for (const status of [404, 401]) {
    respond({}, status);
    initJob(8);
    await settle();
  }
  eq(location.href, '/jobs');
  eq(location.reloads, 1);
  respond({status:'done'});
  initJob(8);
  await settle();
  await advance(800);
  body.insertAdjacentHTML('beforeend', '<pre id="joblog"></pre>');
  const pre = $('#joblog');
  renderLog(pre, 'x\n'.repeat(6001));
  eq(pre.childNodes.length, 6000);
  pre.textContent = '✗\n⚠\n11:30:51 ▶\n✓\na … b\n<foo>';
  offline();
  initJob(8);
  await settle();
  eq([...pre.children].map(e => e.className), ['l-err','l-warn','l-stage','l-ok','l-beat','']);
  check($('#run-info').textContent.includes('1)'));
  respond(null, 503);
  await advance(1500);
  check($('#run-info').textContent.includes('2)'));
  Object.defineProperty(document, 'hidden', {value: true, configurable: true});
  respond({status:'queued', text:'новый', reset:true, offset:15});
  await advance(3000);
  eq(pre.textContent, 'новый\n');
  delete document.hidden;
  body.insertAdjacentHTML('beforeend','<input type="checkbox" id="log-follow">');
  respond({status:'running', text:'x', idle:120, progress:0.8, step:'OCR'});
  await advance(5000);
  check(requests.at(-1).url.endsWith('offset=15'));
  eq($('#step').textContent, 'OCR · 80%');
  check($('#run-info').textContent.includes('120'));
  respond({status:'running', idle:2});
  await advance(1500);
  check($('#run-info').textContent.includes('2 с'));
  respond({status:'failed', stopping:true});
  await advance(1500);
  await advance(800);
  eq(location.reloads, 3);
}

async function editFindings() {
  body.innerHTML = ['flt-type','flt-q','flt-src','flt-status','e-type','e-fix','e-good','e-note'].map(id => '<input id="'+id+'">').join('')
    + '<span id="flt-n"></span><section class="job-head"><input name="revision"></section><b id="dirty-report" hidden></b>'
    + '<div id="viewer"><img id="viewer-img"><b id="viewer-title"></b></div><div id="editor"><button id="e-save"></button></div>'
    + '<table id="findings">' + ['lt','spell','ai','unit','toc'].map((rule,i) =>
      '<tr data-id="'+i+'" data-rule="'+rule+'" data-type="Ошибка" data-status="new"><td></td><td class="pg" data-page="2"></td><td></td>'
      + '<td class="f-src" data-mark="&amp; … mark … mark … — … нет">&amp; mark mark</td><td class="f-fix" data-mark="тест">тест</td>'
      + '<td class="f-note">смысл</td><td class="acts"><button data-act="rejected"></button><button data-act="edit"></button></td></tr>').join('') + '</table>';
  delete $$('.f-fix')[2].dataset.mark;
  initJob(7, 3, 1);
  eq($('.f-src').textContent, '& mark mark');
  eq($$('mark', $('.f-src')).map(m => m.textContent), ['&','mark','mark']);
  for (const [value, n] of [['spell',2],['ai',1],['rules',1],['data',1],['',5]]) {
    $('#flt-src').value = value;
    fire($('#flt-src'), 'change');
    eq($('#flt-n').textContent, 'Показано: ' + n);
  }
  $('#flt-type').value = 'Ошибка';
  $('#flt-status').value = 'new';
  fill($('#flt-q'), 'MARK');
  $('.pg').click();
  $('#viewer-img').click();
  check($('#viewer').classList.contains('on') && $('#viewer-img').src.endsWith('/7/page/2.png'));
  $('#viewer').click();
  check(!$('#viewer').classList.contains('on'));
  const reject = $('[data-act=rejected]'), save = $('#e-save');
  const click = async el => { el.click(); await settle(); };
  for (const response of [[{error:'старое'},409],[{detail:'детали'},400],[{},502],[{},200]]) {
    respond(...response);
    await click(reject);
    eq($('#findings tr').dataset.status,'new');
  }
  eq(notices.length, 4);
  respond({revision:2});
  await click(reject);
  eq($('#flt-n').textContent, 'Показано: 4');
  eq($('[name=revision]').value, '2');
  check(!$('#dirty-report').hidden);
  $('#dirty-report').remove();
  respond({revision:3});
  await click(reject);
  eq(requests.at(-1).body, {status:'new',generation:3,revision:2});
  $('[data-act=edit]').click();
  fill($('#e-good'),'');
  await click(save);
  fill($('#e-good'),'тест … книга');
  await click(save);
  fill($('#e-good'),'mark');
  fill($('#e-fix'),'& mark mark');
  await click(save);
  fill($('#e-fix'),'mark');
  fill($('#e-note'),'  ');
  await click(save);
  eq(notices.length,8);
  fill($('#e-note'),'уточнить');
  fill($('#e-type'),'Требует проверки автором');
  offline();
  await click(save);
  check($('#editor').classList.contains('on') && notices.at(-1).includes('offline'));
  eq($('#e-note').value, 'уточнить');
  respond({revision:4});
  await click(save);
  eq($('.f-fix').textContent,'—');
  eq($('.f-note').textContent, 'уточнить');
  check(!$('#editor').classList.contains('on'));
  fill($('#e-type'),'Ошибка');
  $$('.acts [data-act=edit]')[1].click();
  respond({revision:5});
  await click(save);
  eq(requests.at(-1).body.revision,4);
}

async function rebuild() {
  body.innerHTML = '<button id="rebuild"></button><span id="rebuild-msg"></span><textarea id="summary" data-orig="x">x</textarea>';
  initJob(1, 1, 3);
  for (const [data, status, result] of [[null,0,'связи'], [undefined,502,'502'], [{error:'ошибка'},400,'ошибка'],
      [{detail:'детали'},409,'детали'], [undefined,200,'подтвердил'], [null,200,'подтвердил'],
      [{ok:true},200,'подтвердил'], [{ok:false,passed:24,total:25,count:1},200,'нарушения'],
      [{ok:true,passed:25,total:25,count:1},200,'PASS']]) {
    if (status) respond(data,status); else offline();
    $('#rebuild').click();
    check($('#rebuild').disabled && $('#summary').readOnly);
    await settle();
    check($('#rebuild-msg').textContent.includes(result));
    eq(requests.at(-1).body.summary, status ? 'итог' : undefined);
    fill($('#summary'),'итог');
    if (data?.total) await advance(1200);
    else check(!$('#rebuild').disabled && !$('#summary').readOnly);
    // Имитация новой страницы после успешной перезагрузки.
    $('#rebuild').disabled = $('#summary').readOnly = false;
  }
  eq(location.reloads,2);
  $('#summary').remove();
  respond({detail:'не удалось собрать'},409);
  $('#rebuild').click();
  await settle();
  eq(requests.at(-1).body,{generation:1,revision:3});
  check(!$('#rebuild').disabled && $('#rebuild-msg').textContent.includes('не удалось собрать'));
}

async function settings() {
  const template = '<form id="sform"><section class="group" id="g"><div class="setting" id="set-api"><input><button type="button" class="toggle"></button>'
    + '<span class="title">Ключ</span></div><div class="setting" data-search="слово"></div><div class="setting"></div></section><input id="outside"></form>'
    + '<section class="group" style="margin-top:350px"></section><div class="side"><a data-g="g"></a></div><i id="dirty"></i><input id="s-search">';
  for (const hash of ['', '#set-bad', '#%ff', '#set-api']) {
    location.hash = hash;
    body.innerHTML = template;
    initSettings();
  }
  await advance(50);
  check($('#set-api').classList.contains('focus'));
  $('.toggle').click();
  $('.toggle').click();
  check($('.toggle').textContent.includes('Свернуть'));
  fire(window,'scroll');
  check($('.side a').classList.contains('on'));
  fire(window,'beforeunload');
  fill($('.setting input'),'ok');
  fill($('#outside'),'x');
  check($('.setting').classList.contains('changed'));
  fire(window, 'beforeunload');
  fire($('#sform'),'submit');
  eq($('#dirty').textContent,'');
  for (const q of ['ключ','не найдено','']) {
    fill($('#s-search'),q);
    eq($('.group').style.display, q === 'не найдено' ? 'none' : '');
  }
}

async function integrations() {
  body.innerHTML = '<input id="ldap-login" value="user"><input id="ldap-pw"><button></button><span class="bk-out"></span>';
  const b = $('button'), out = $('.bk-out');
  answer = null;
  await restoreBackup('1 + 2', b);
  eq(requests.length,0);
  answer = ' ВОССТАНОВИТЬ ';
  for (const fn of [() => testLdap(b), () => verifyBackup('1 + 2', b), () => restoreBackup('1 + 2', b)]) {
    offline(); await fn();
    check(out.textContent.includes('offline'));
    for (const [data,status,detail] of [[null,200,'200'],[{detail:'нет копии'},404,'нет копии'],
      [{ok:true,answer:'готово'},500,'500'],[{ok:false,answer:'повреждена'},200,'повреждена']]) {
      respond(data,status); await fn();
      check(out.textContent.includes('❌') && out.textContent.includes(detail) && !b.disabled);
    }
    respond({ok:true, answer:'работает'}); await fn();
    check(out.textContent.includes('работает'));
  }
  check(requests.at(-1).url.includes('1%20%2B%202'));
  eq(requests.at(-1).body.get('confirm'),'ВОССТАНОВИТЬ');
  for (const [data,status,expected] of [[null,0,'связи'],[undefined,500,'500'],[{error:'a'},409,'a'],[{detail:'b'},400,'b'],
      [{},403,'403'],[{ok:false,detail:'отказ'},403,'отказ'],[{ok:false},200,'ошибка'],[{ok:true},200,'связь есть'],[{ok:true,answer:'готово'},200,'готово']]) {
    if (status) respond(data,status); else offline();
    await testConn(status === 200 ? '/settings/test-ai' : '/job',b,status === 200 ? out : null);
    check(out.textContent.includes(expected) && !b.disabled);
  }
  confirmed = false;
  await genToken(b);
  confirmed = true;
  respond({},500); await genToken(b);
  eq(location.reloads,0);
  respond({token:'тест'}); await genToken(b);
  eq(prompts.at(-1)[1], 'тест');
  eq(location.reloads,1);
}

module.exports = [upload, jobs, logPolling, editFindings, rebuild, settings, integrations];
