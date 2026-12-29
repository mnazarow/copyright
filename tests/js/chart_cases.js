function dashboard() {
  window.Chart = Chart;
  document.documentElement.classList.add('dark');
  body.innerHTML = '<form id="afilters"><div class="seg" data-name="period"><button type="button" data-v="custom"></button></div>'
    + '<div class="custom-dates"></div><input name="q"><input name="from"><input name="to"><input id="extra">'
    + ['type','source','family','batch','author','department','doc_type','status'].map(k => '<select name="'+k+'"></select>').join('')
    + '<button type="button" id="freset"></button></form><div id="chips"></div><div class="menu"><button data-menu></button></div>'
    + '<button data-export="/export"></button><button data-export="/export?format=csv"></button>'
    + '<div class="ch-tools"><button id="orphan"></button></div><button id="copylink"></button>'
    + '<div id="explorer"><input id="ex-text"><input type="checkbox" id="ex-all"><button data-bulk="accepted"></button>'
    + '<button id="ex-prev"></button><button id="ex-next"></button><button data-ex="csv"></button>'
    + '<table id="ex-table"><tbody></tbody></table><i id="ex-count"></i><i id="ex-sub"></i><i id="ex-page"></i></div>'
    + '<div id="kpi-foot"></div><div id="prev-period"></div><div id="t-insight"></div>'
    + 'docs pages density per_doc author_share precision reviewed_share verify_rate avg_duration sec_per_page'.split(' ')
      .map(k => '<div id="k-'+k+'"><b></b><i></i></div>').join('');
  const card = (id, html) => '<div class="ch-card" id="c-'+id+'" data-kind="'+ (html ? 'html' : 'chart') +'" data-id="'+id+'">'
    + '<h3>Итог</h3><div class="ch-tools"><button data-view="table"></button><button data-view="chart"></button>'
    + ['csv','png','help','other'].map(a => '<button data-act="'+a+'"></button>').join('')+'</div>'
    + '<div class="ch-empty"></div>'+(html ? '' : '<div class="ch-body"><canvas></canvas></div>')+'<div class="ch-table"></div></div>';
  for (const id of 'types sources status systemic rules density position perdoc pages duration stages preflight verify doctypes depts t-types t-sources t-docs t-pages t-density t-families t-author t-precision t-verify t-duration'.split(' '))
    body.insertAdjacentHTML('beforeend',card(id,false));
  for (const id of 'recs heat authors ruletab pagestop recurring unknown t-rules t-new t-famtab t-calendar t-weekhour'.split(' '))
    body.insertAdjacentHTML('beforeend',card(id,true));
}

async function cards() {
  eq(nf(null),'—');
  eq(nf(NaN),'—');
  eq(short('',1),'');
  eq(short('очень длинный',4),'оче…');
  eq(seqColor(1,0),SEQ.at(-1));
  eq(seqInk(1,0),'#fff');
  eq(seqInk(1,3),'#0b1019');
  eq(toCsv(['a','b'],[[null,undefined],['x\ry','a"b']]),'\ufeffa;b\r\n;\r\n"x\ry";"a""b"');
  eq(toCsv(['текст','число'],[['=A1',-5],['\x01+12','@a'],['\t7','📚']]),
    "\ufeffтекст;число\r\n'=A1;-5\r\n'+12;'@a\r\n'\t7;📚");
  eq(markLatin(null,'latin'),'');
  check(markLatin('oоo','mixed').includes('кириллическая'));
  check(markLatin('ОoО','mixed').includes('латинская'));
  eq(markLatin('<b>','unit'),'&lt;b&gt;');
  check(statusPill('old').includes('Не просмотрено'));
  setData('missing',[],[]); renderTable('unknown-id'); renderTable('authors');
  mkChart('unknown-id'); setHtml('unknown-id'); addShareToggle('missing');
  initCards();
  $('#orphan').click();
  const card = cardEl('types'), click = selector => $(selector,card).click();
  click('[data-view=table]');
  click('[data-act=png]');
  mkChart('types',{},['Столбец'],[[null],[5],['<текст>']]);
  click('[data-view=table]');
  eq($$('td',card).map(x => x.textContent),['—','5','<текст>']);
  click('[data-act=help]');
  check(card.classList.contains('help-on'));
  click('[data-act=other]');
  click('[data-act=csv]');
  await advance(500);
  click('[data-view=chart]');
  click('[data-act=png]');
  eq(downloads,['Итог.csv','Итог.png']);
  setData('authors',[],[]);
  $('#c-authors [data-view=table]').click();
  $('[data-menu]').click();
  check($('.menu').classList.contains('open'));
  $('#copylink').click();
  eq(prompts[0][1],'/');
  await advance(1600);
  navigator.clipboard = {writeText: async text => eq(text, '/')};
  $('#copylink').click();
  await settle();
  eq($('#copylink').textContent, 'Скопировано ✓');
  await advance(1600);
  eq($('#copylink').textContent,'Ссылка');
  const x = CH.types.chart;
  plugins.bgWhite.beforeDraw(x);
  const drawn = [];
  x.ctx.fillText = (...a) => drawn.push(a);
  x.data = {datasets:[{data:[3.25,0]},{}]};
  x.getDatasetMeta = i => ({hidden:i===1, data:[{x:1,y:2},{x:2,y:3}]});
  const end = plugins.endLabels.afterDatasetsDraw;
  end(x,null,null); end(x,null,{on:false}); end(x,null,{on:true});
  x.options.indexAxis = 'y';
  end(x,null,{on:true,fmt:(v,i) => v+' / '+i});
  eq(drawn,[['3,3',1,-7],['3.25 / 0',7,2]]);
  const ref = opts => plugins.refLine.afterDatasetsDraw(x,null,opts);
  x.scales = {};
  ref(null);
  x.scales = {y:{max:7,min:1,getPixelForValue:y=>10*y}, x:{left:10,right:100}};
  ref({value:null});
  ref({value:3,label:'среднее'});
  ref({lines:[{value:2,label:'A'},{value:4,label:'B',color:'#000',width:2},{},{value:null},{value:9},{value:0}]});
  eq(drawn.slice(2),[['среднее',96,27],['A',96,17],['B',14,37]]);
  hbar('types',[{label:'ab',n:1}]);
  const ctx = {getLabelForValue: () => 'x'.repeat(50)};
  const tick = CH.types.chart.options.scales.y.ticks.callback;
  eq(tick.call(ctx,0).length,34);
  Object.defineProperty(window,'innerWidth',{value:480, configurable:true});
  eq(tick.call(ctx,0).length,16);
  delete window.innerWidth;
  vbar('types',['a'],[3]);
  eq(CH.types.chart.options.scales.x.ticks.callback.call(ctx,0).length,18);
  line('types',Array(32).fill('март'),[{label:'Даты',data:[null]}]);
  const l = CH.types.chart;
  eq(l.data.datasets[0].pointRadius,0);
  eq(l.options.scales.y.ticks.callback(2),'2');
  eq(l.options.plugins.tooltip.callbacks.label({raw:2,dataset:{label:'Количество'}}),'Количество: 2');
  line('types',['понедельник'],[{label:'время',data:[4]}],{goal:5});
  eq(CH.types.chart.options.plugins.refLine.lines[0].label,'цель 5');
  stacked('types',['a'],{abc:[1]},srcColor);
  eq(CH.types.rows,[['a',1]]);
  setKpi('pages',3,0,' стр.');
  eq($('#k-pages b').textContent,'3 стр.');
}
cards.setup = dashboard;

async function filters() {
  eq(seqColor(0,2),'#f4f6f9');
  syncForm();
  initCards();
  body.innerHTML = '<form id="afilters"><div class="seg" data-name="period"><button type="button" data-v="custom"></button></div>'
    + '<div class="custom-dates"></div><input name="q"><select name="type"></select><input id="anonymous"></form>'
    + '<b id="prev-period"></b><div id="chips"></div><button id="freset"></button><button data-export="/export"></button><button data-export="/export?x=1"></button>'
    + '<div id="c-recs"><div class="ch-empty"></div><div class="ch-table"></div></div>';
  let changed = 0;
  location.search = '?q=abc';
  initFilters({},() => changed++);
  eq($('[name=q]').value,'abc');
  fillOptions({sources:[],statuses:[],families:[],batches:[],types:['A']});
  $('.chip').click();
  eq(location.href,'/');
  $('.seg').click();
  $('.seg button').click();
  $('.seg button').click();
  eq((Date.parse(F.to)-Date.parse(F.from))/86400000,29);
  fire($('#anonymous'),'input');
  fill($('[name=q]'),'hello');
  fill($('[name=q]'),'мир');
  await advance(400);
  fill($('[name=type]'),'A');
  await advance(0);
  for (const a of $$('[data-export]')) {
    a.click();
    check(location.href.includes('type=A') && location.href.startsWith(a.dataset.export));
  }
  $('#freset').click();
  eq(changed,6);
  eq(location.href,'/');
  renderRecs([{level:'warning',action:{type:'setting', label:'Изменить'}}]);
  check($('#c-recs').textContent.includes('нет прав'));
  renderCompare({filters:{},prev_period:{},compare:{}});
}
filters.setup = function () { body.dataset.role = 'author'; window.Chart = Chart; };

async function analytics() {
  const stat = {key:'spell',n:11,label:'Замечания',docs:2,items:12,density:5,rule:'spell',source:'spell',
    accepted:1,rejected:10,new:0,precision:9,setting:'spell',findings:11};
  const unnamed = {...stat, key:'', n:0, density:null, precision:null, setting:null,source:'other'};
  const stats = [stat,unnamed];
  const d = {options:{types:['Орфография'], sources:[stat], statuses:[{key:'new',label:'Новое'}],
    families:[stat],batches:[{date:'01',id:2,n:3,first:'каталог'}],authors:['Иван'],departments:['a'],doc_types:['b']},
    kpi:{docs:2,failed:1,auto_hidden:4,density:3},by_type:[stat,{label:'Орфография',key:'Орфография',n:2}],
    by_source:stats,by_status:[{...stat,key:'new'}],systemic:{single:1,systemic:2,systemic_occ:5},
    top_rules:stats,rules:stats.concat([{...stat,precision:88}]), density:[{...stat,name:'1',id:3,verify_ok:true},{name:'2',id:5}],
    goals:{density:2,precision:90,author_share:40,verify_rate:0}, goal_state:{density:'bad', precision:'ok'},
    heatmap:{cols:['A','B'],rows:[{name:'1',id:3,values:[0,4]}]},position:stats,per_doc_hist:stats,pages_hist:stats,
    duration:[{name:'1',id:3,x:5,y:10}],stages:stats,preflight:stats,verify_fail:stats,pages_top:[stat],
    recurring:[{bad:'ошипка',good:'ошибка',type:'Орфография'}, {bad:'нет'}],
    unknown:[{word:'новое'},{word:'слово',whitelisted:true}],recommendations:[],
    by_author:stats,by_doc_type:stats,by_department:stats};
  const row = {id:1, job:7,revision:4,generation:1, status:'new', type:'Орфография',rule:'mixed',bad:'кoт',good:'кот',systemic:5,edited:true};
  const findings = {rows:[row,{...row,id:2,type:'Другое',locked:true,systemic:0,edited:false}],total:51};
  const ok = value => ({ok:true,json:async()=>value});
  const success = async (url, opts) => ok(opts.method === 'POST' ? {ok:true} : url.includes('/findings') ? findings : d);
  offline();
  await initAnalytics();
  await settle();
  check(notices.at(-1).includes('аналитики'));
  reply = success;
  await loadAnalytics();
  await settle();
  eq($('#ex-page').textContent, '1–50 из 51');
  check($('#kpi-foot').textContent.includes('заданий с ошибкой'));
  check($('#c-ruletab').textContent.includes('нет решений'));
  $('#ex-all').click();
  eq($$('#ex-table input:checked').length,1);
  confirmed = false;
  await bulk('accepted');
  confirmed = true;
  $('[data-bulk]').click();
  await settle();
  eq(requests.find(r=>r.url.endsWith('/bulk')).body.items,[{job:7,id:1,generation:1,revision:4}]);
  await bulk('accepted');
  $('#ex-all').click();
  respond({error:'занято'},409);
  await bulk('rejected');
  await settle();
  check(notices.includes('занято'));
  check($('#ex-all').disabled && $('[data-bulk]').disabled && !EX.rows.length);
  reply = success;
  await loadAnalytics();
  await settle();
  $('#ex-next').click();
  await settle();
  eq($('#ex-page').textContent,'51–51 из 51');
  $('#ex-prev').click();
  fill($('#ex-text'),'тест');
  await advance(350);
  $('[data-ex]').click();
  check(decodeURIComponent(location.href).includes('text=тест'));
  $('[data-show]').click();
  await settle();
  check($('#ex-count').textContent.includes('ошипка'));
  $('#ex-next').click();
  await settle();
  $('#ex-clear').click();
  await settle();
  eq(EX.bad,'');
  eq(EX.offset,0);
  EX.offset = 100;
  await loadExplorer();
  eq(EX.offset,50);
  check(requests.at(-1).url.includes('offset=50'));
  respond({rows:[],total:0});
  await loadExplorer();
  eq(EX.offset,0);
  check($('#ex-table').textContent.includes('Замечаний нет'));
  const callback = id => CH[id].chart.options.plugins.tooltip.callbacks;
  eq(callback('systemic').afterLabel({dataIndex:0}),'');
  check(callback('systemic').afterLabel({dataIndex:1}).includes('5'));
  for (const i of [0,1]) {
    const item = {dataIndex:i};
    check(callback('density').afterLabel(item).includes(i ? '✕' : '✓'));
    eq(callback('density').title([item]), String(i+1));
    check(callback('rules').afterLabel(item).startsWith('Источник'));
  }
  for (const id of ['verify','stages']) eq(callback(id).title([{dataIndex:0}]),stat.label);
  for (const id of ['preflight','doctypes','depts']) check(callback(id).afterLabel({dataIndex:0}).length>5);
  check(callback('duration').label({raw:d.duration[0]}).includes('10 с'));
  for (const id of ['stages','doctypes','depts']) check(CH[id].chart.options.plugins.endLabels.fmt(1).startsWith('1'));
  for (const [id,axis] of [['rules','y'],['density','x']]) {
    const o = CH[id].chart.options, e = {native:{target:body}};
    const ctx = {getLabelForValue:()=> 'x'.repeat(50)};
    eq(o.scales[axis].ticks.callback.call(ctx,0).length, axis === 'x' ? 22 : 40);
    for (const els of [[],[{index:0}]]) {
      o.onHover(e,els);
      eq(body.style.cursor,els.length ? 'pointer' : 'default');
    }
    o.onClick(e,[]);
  }
  reply = success;
  $('#freset').click();
  await settle();
  eq(EX.offset,0);
  const selected = [];
  onFilterChange = () => selected.push(qs());
  for (const id of ['types','sources','status','rules','density','doctypes','depts','duration']) {
    const o = CH[id].chart.options;
    o.onClick({},[{index:0}]);
    if (['doctypes','depts'].includes(id)) o.onClick({},[{index:1}]);
    if (id === 'duration') o.onClick({},[]);
  }
  eq(selected.length,6);
  eq(location.href,'/job/3');
  $('[data-author]').click();
  $('[data-rule]').click();
  $('.hc').click();
  await advance(400);
  eq([F.type,F.job],['A','3']);
  for (const id of ['density','verify']) $('#c-'+id+' [data-view=table]').click();
  renderAnalytics({...d,goals:{},kpi:{docs:1},verify_fail:[]});
  eq($$('#c-verify tbody tr').length,0);
  check($('#c-verify .ch-empty').textContent.includes('25'));
  eq($$('#c-density tbody tr').length,2);
  renderAnalytics({...d,goals:{},kpi:{docs:0},verify_fail:[],by_author:[]});
  check(body.classList.contains('a-empty'));
  renderRecs([{level:'info',action:{type:'unexpected',label:'неизвестно'}}]);
  await $('[data-rec]').onclick();
  check(notices.at(-1).includes('Неизвестное действие'));
  renderRecs([{level:'info'},...['link','setting','whitelist','glossary'].map(type=>({level:'info',title:type,action:{type,label:'ok',href:'/'}}))]);
  const buttons = $$('#c-recs [data-rec]');
  eq(buttons.length,3);
  confirmed = false;
  await buttons[0].onclick();
  confirmed = true;
  respond({detail:'отказ'},400);
  await buttons[0].onclick();
  check(notices.at(-1).includes('отказ'));
  respond({ok:true});
  for (const b of buttons) { await b.onclick(); check(b.disabled); }
  check(!canGloss({bad:'Слово',good:'слово'}) && !canGloss({bad:'фраза.',good:'тест'}));
  confirmed = false;
  const gloss = $('[data-gl]');
  await gloss.onclick();
  confirmed = true;
  respond(undefined,502);
  await gloss.onclick();
  eq(notices.at(-1),'HTTP-502');
  for (const data of [undefined,null,{ok:false,error:'отказ'}]) {
    respond(data);
    await gloss.onclick();
    check(!gloss.disabled && !gloss.textContent.includes('Уже есть'));
  }
  for (const added of [false,true]) {
    renderRecurring(d.recurring);
    respond({ok:true,added});
    await $('[data-gl]').onclick();
    eq($('[data-gl]').textContent,added ? 'Добавлено ✓' : 'Уже есть');
  }
  $('#wl-all').click();
  check(!$('#wl-add').disabled);
  offline();
  await $('#wl-add').onclick();
  eq(notices.at(-1),'offline');
  reply = success;
  await $('[data-w1]').onclick();
  await settle();
  // Запоздавший ответ предыдущего фильтра не меняет список и состояние кнопок.
  for (const fn of [loadAnalytics,loadExplorer]) {
    for (const fail of [false,true]) {
      let finish;
      reply = () => new Promise((resolve,reject) => { finish = () => fail ? reject(Error()) : resolve(ok({})); });
      const stale = fn();
      reply = success;
      await fn();
      finish();
      await stale;
      eq(EX.rows.length,2);
    }
  }
  // Независимый поиск уже вернул актуальные строки, пока загружалась сводка.
  let failSummary;
  reply = () => new Promise((resolve,reject) => { failSummary = reject; });
  const pending = loadAnalytics();
  reply = success;
  await loadExplorer();
  failSummary(Error('timeout'));
  await pending;
  eq(EX.rows.length,2);
  for (const fn of [loadExplorer, loadAnalytics]) {
    respond({rows:[...findings.rows,{...row,id:3}],total:3});
    await loadExplorer();
    $('#ex-all').click();
    eq($$('#ex-table input:checked').length,2);
    $('#ex-table input').click();
    check($('#ex-all').indeterminate && !$('#ex-all').checked);
    offline();
    const refresh = fn();
    check($('[data-bulk]').disabled && !$('#ex-all').indeterminate);
    await refresh;
    check($('#ex-count').textContent.includes('Не удалось'));
    eq(EX.rows.length,0);
  }
  for (const invalid of [null,{}, {rows:[],total:-1}]) {
    respond(invalid);
    await loadExplorer();
    check($('#ex-all').disabled && $('#ex-count').textContent.includes('Не удалось'));
  }
}
analytics.setup = dashboard;

async function trends() {
  renderTypes();
  renderFamilies({families:[]});
  offline();
  initTrends();
  await settle();
  check(notices.at(-1).includes('трендов'));
  const compare = {};
  Object.keys(CMP_FMT).forEach((key,i) => {
    const delta = [1,-1,0,null][i%4];
    compare[key] = {delta,cur:2,prev:2-delta,pct:i===1?null:delta,verdict:['up','worse','same','down'][i%4]};
  });
  const r = {label:'<Тип>',delta_pct:56,cur:5,prev:1,spark:[2,3]};
  const t = {options:{sources:[{key:'spell',label:'Слова'}],types:[],families:[],batches:[],statuses:[]},
    goals:{density:4,precision:80},compare,filters:{},prev_period:{},gran:'week',labels:['A','B'],future_labels:['C'],
    series:Object.fromEntries(Object.keys(compare).map(k=>[k,[2,3]])),density_ma:[2,3],density_trend:[2,3],density_forecast:[4],
    density_slope:1,by_type:{Орфография:[1,0],Иное:[3,0]},by_source:{Слова:[1,2]},
    rules:[r],has_before:true,new_rules:[r],gone_rules:[r],new_pairs:[{bad:'1',good:'2',n:3}],new_words:[{word:'Тест',n:4}],
    families:[{family:'Том',versions:[{id:3,name:'А'},{id:4,name:'Б'}],change_pct:-50}],
    calendar:Array.from({length:10},(_,i)=>({d:'2025-09-'+String(i+1).padStart(2,'0'),docs:i,findings:i})),
    weekday_hour:[[1,0,2]]};
  for (const fail of [true,false]) {
    let finish;
    reply = () => new Promise((resolve,reject) => { finish = () => fail ? reject(Error()) : resolve({ok:true,json:async()=>({})}); });
    const stale = loadTrends();
    respond(t);
    await loadTrends();
    finish();
    await stale;
    eq(TD,t);
  }
  check($('#t-insight').textContent.includes('<Тип>'));
  check(CH['t-density'].chart.updated);
  addShareToggle('t-types');
  eq($$('.share-tg').length,1);
  $('.share-tg input').click();
  eq(CH['t-types'].rows,[['A',25,75],['B',0,0]]);
  for (const id of ['t-types','t-sources']) {
    const o = CH[id].chart.options;
    const cb = o.plugins.tooltip.callbacks;
    const share = id === 't-types';
    eq(cb.label({raw:25,dataset:{label:'A'}}),o.scales.y.ticks.callback(25).replace(/^/,'A: '));
    eq(cb.footer([{dataIndex:0}]),share?'':'Всего: 1');
  }
  const lineOpts = CH['t-precision'].chart.options;
  eq(lineOpts.plugins.tooltip.callbacks.label({raw:null}),null);
  eq(lineOpts.plugins.tooltip.callbacks.label({dataset:{label:'A'},raw:50}),'A: 50 %');
  eq(lineOpts.scales.y.ticks.callback(50),'50 %');
  check(!lineOpts.plugins.legend.labels.filter({datasetIndex:0},{datasets:[{noLegend:true}]}));
  eq($('.cal-head span').textContent,'сен');
  $('[data-d]').click();
  check(location.href.includes('from=2025-09-01'));
  $('#c-t-families [data-view=table]').click();
  renderFamilies(t);
  eq($$('#c-t-families th').length,6);
  renderFamilies({families:[]});
  eq($$('#c-t-families td').length,0);
  renderNew({has_before:false,new_rules:[],gone_rules:[],new_pairs:[],new_words:[]});
  check($('#c-t-new').textContent.includes('все сочтено новым'));
  eq(spark([1]),'');
  check(deltaCell(null,true).includes('нет базы') && deltaCell(0.01,false).includes('= 0'));
  check(deltaCell(-1,false).includes('хуже'));
  for (const delta of [-1,1,0,null]) {
    compare.density = {cur:1,prev:2,pct:delta,delta};
    insight({...t,density_slope:delta});
    check(!$('#t-insight').hidden);
  }
  insight({...t,compare:{density:{cur:null}},rules:[],has_before:false,density_slope:null});
  check($('#t-insight').hidden);
  renderTrends({...t,goals:{},compare:{...compare,density:{...compare.density,verdict:'same'}},density_trend:[null,null]});
}
trends.setup = dashboard;
module.exports = [cards, filters, analytics, trends];
