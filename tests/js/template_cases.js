// Выполняем обработчики из шаблонов с тестовыми значениями полей Jinja.
async function templateBindings() {
  const calls = [];
  body.innerHTML = '<div class="nav"></div><div class="codes">123</div><input id="profile-pick" value="A"><i id="ai-test-out"></i>'
    + '<form id="uform">' + ['login','name','email','department','role','active','password'].map(n => '<input name="'+n+'">').join('')
    + '</form><div id="uf-title"></div><i id="pw-hint"></i>';
  const bindings = {location, confirm, navigator, $: s => document.querySelector(s)};
  for (const name of ['testLdap','genToken','testConn','restoreBackup','verifyBackup','closeEditor','closeViewer','initSettings',
      'initJob','pollJobsTable','initAnalytics','initTrends']) bindings[name] = (...args) => calls.push([name,...args]);
  window.print = () => calls.push(['print']);
  navigator.clipboard = {writeText: text => calls.push(['copy',text])};
  const evaluate = (name, more = {}) => {
    const params = {...bindings, ...more};
    const result = name === 'admin_users.html' ? '{handlers,editUser,newUser}' : '{handlers}';
    return new Function(...Object.keys(params),templates[name] + '\nreturn ' + result)(...Object.values(params));
  };
  for (const name of Object.keys(templates)) {
    const {handlers} = evaluate(name);
    for (const handler of handlers) {
      const button = document.createElement('button');
      const result = handler.call(button);
      if (name === '_filters.html') eq(result,false);
      if (typeof result === 'boolean' && result) {
        confirmed = false;
        eq(handler.call(button),false);
        confirmed = true;
      }
    }
  }
  check(document.querySelector('.nav').classList.contains('open'));
  eq(location.href,'/settings?applied=A');
  eq(calls.find(c => c[0] === 'initJob'),['initJob',7,7,7]);
  eq(calls.find(c => c[0] === 'copy'),['copy','123']);
  check(calls.some(c => c[1] === '/settings/test-ai?full=1'));
  check(calls.some(c => c[1] === '/job/7/bitrix?generation=7'));
  const users = evaluate('admin_users.html');
  const f = document.querySelector('form');
  for (const source of ['ldap','oidc','local']) {
    users.editUser({source,login:'Иван',role:'author',name:'Иван',department:'дела',email:'mail'});
    eq(f.password.disabled,source !== 'local');
    check(f.login.readOnly && f.department.value === 'дела');
    users.newUser();
    check(!f.password.disabled && !f.login.readOnly && !f.login.value);
  }
  for (const theme of ['dark','light',null]) {
    evaluate('base.html', {localStorage:{getItem:() => theme}});
    eq(document.documentElement.classList.contains('dark'), theme === 'dark');
  }
  window.mermaid = {initialize: o => calls.push(['docs',o.theme])};
  evaluate('docs.html');
  eq(calls.at(-1),['docs','base']);
  const qr = document.createElement('div');
  qr.id = 'totp-qr'; qr.dataset.uri = 'otpauth://test';
  body.append(qr);
  evaluate('_totp_setup.html');
  window.qrcode = () => ({addData: v => eq(v,qr.dataset.uri), make() {}, createSvgTag: () => '<svg></svg>'});
  evaluate('_totp_setup.html');
  check(qr.querySelector('svg'));
}
module.exports = [templateBindings];
