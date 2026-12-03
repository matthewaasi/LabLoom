const $ = selector => document.querySelector(selector);
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};
const state = { services: [], catalog: {}, manage: false, session: false };
const editor = $('#editor');
const form = $('#integration-form');

async function api(path, body) {
  const options = body === undefined ? {} : {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body)
  };
  const response = await fetch('/api/' + path, options);
  const data = await response.json();
  if (!response.ok) {
    if (response.status === 401 && state.session) showSession();
    throw new Error(data.error);
  }
  return data;
}

function button(label, callback) {
  const node = element('button', label);
  node.type = 'button';
  node.onclick = callback;
  return node;
}

function render() {
  const container = $('#groups');
  const term = $('#filter').value.toLowerCase().trim();
  const matches = state.services.filter(service =>
    [service.name, service.group, state.catalog[service.kind][0]].some(value => value.toLowerCase().includes(term)));
  const online = state.services.filter(service => service.snapshot.status === 'online').length;
  const errors = state.services.filter(service => service.snapshot.status === 'error').length;
  $('#summary').textContent = state.services.length
    ? [online + ' online', errors ? errors + ' need attention' : '', state.services.length + ' configured'].filter(Boolean).join(' · ')
    : 'Your homelab at a glance';
  const nodes = [];
  for (const group of new Set(matches.map(service => service.group))) {
    const section = element('section', undefined, 'group');
    section.append(element('h2', group));
    const grid = element('div', undefined, 'grid');
    for (const service of matches.filter(item => item.group === group)) grid.append(card(service));
    section.append(grid);
    nodes.push(section);
  }
  if (!nodes.length) {
    const empty = element('div', undefined, 'empty');
    empty.append(element('h2', term ? 'No matching integrations' : 'Add your first integration'));
    if (!term) {
      empty.append(element('p', 'Connect a service to see its status here.'));
      const add = button('Add integration', () => edit());
      add.className = 'primary';
      empty.append(add);
    }
    nodes.push(empty);
  }
  container.replaceChildren(...nodes);
  $('#manage').textContent = state.manage ? 'Done' : 'Manage';
  if (state.manage) {
    const actions = element('div', undefined, 'manage-footer');
    if (state.passwordless) {
      actions.append(button('Require a password', () => {
        $('#password-form').reset();
        $('#password-error').textContent = '';
        $('#password-editor').showModal();
      }));
    } else {
      actions.append(button('Turn off password', async () => {
        if (confirm('Anyone who can reach LabLoom will be able to manage integrations. Turn off the password?')) {
          await changeAccess('passwordless', {});
        }
      }), button('Sign out', () => changeAccess('logout', {})));
    }
    container.append(actions);
  }
}

function card(service) {
  const result = service.snapshot;
  const article = element('article', undefined, 'card');
  const top = element('div', undefined, 'card-head');
  top.append(element('span', state.catalog[service.kind][0].slice(0, 2), 'badge'));
  const title = element(service.url.startsWith('tcp:') ? 'span' : 'a', service.name, 'card-name');
  if (title.tagName === 'A') {
    title.href = service.url;
    title.target = '_blank';
    title.rel = 'noopener noreferrer';
  }
  top.append(title);
  const status = {online:'Online', error:'Check setup', pending:'Checking', link:'Link'};
  top.append(element('span', status[result.status], 'status ' + result.status));
  article.append(top);
  if (result.error) article.append(element('p', result.error, 'card-error'));
  const metrics = element('dl');
  for (const [name, value] of Object.entries(result.metrics || {})) {
    const metric = element('div');
    metric.append(element('dt', name), element('dd', value));
    metrics.append(metric);
  }
  if (metrics.children.length) article.append(metrics);
  if (state.manage) {
    const actions = element('div', undefined, 'card-actions');
    actions.append(button('Edit', () => edit(service)),
      button('Earlier', () => update('move', {id:service.id, direction:'up'})),
      button('Later', () => update('move', {id:service.id, direction:'down'})),
      button('Remove', () => {
        if (confirm('Remove ' + service.name + '?')) update('delete', {id:service.id});
      }));
    article.append(actions);
  }
  return article;
}

async function update(action, data) {
  try {
    await api(action, data);
    await refresh(true);
  } catch (error) {
    $('#notice').textContent = error.message;
  }
}

let editing;
function edit(service) {
  editing = service;
  form.reset();
  $('#editor-title').textContent = service ? 'Edit integration' : 'Add integration';
  $('#kind').replaceChildren(...Object.entries(state.catalog).map(([kind, [name]]) => {
    const item = element('option', name);
    item.value = kind;
    return item;
  }));
  if (service) {
    for (const key of ['kind', 'name', 'group', 'url']) form.elements[key].value = service[key];
    form.elements.allow_self_signed.checked = service.allow_self_signed;
  }
  fields();
  editor.showModal();
}

function fields() {
  const kind = $('#kind').value;
  const [name, group, credentials] = state.catalog[kind];
  form.elements.name.placeholder = name;
  form.elements.group.placeholder = group;
  form.elements.url.placeholder = kind === 'apcups' ? 'tcp://192.168.1.10:3551' : 'http://192.168.1.10:8080';
  const labels = {key:'API key or token', username:'Username', password:'Password',
    site_id:'UniFi site ID (optional)', device_id:'Gateway device ID (optional)'};
  $('#credentials').replaceChildren(...credentials.map(field => {
    const label = element('label', labels[field]);
    const input = element('input');
    input.name = field;
    input.type = ['key', 'password'].includes(field) ? 'password' : 'text';
    input.autocomplete = 'off';
    if (editing?.kind === kind) {
      if (field.endsWith('_id')) input.value = editing[field] || '';
      else input.placeholder = 'Leave blank to keep existing';
    }
    label.append(input);
    return label;
  }));
  $('#test-result').textContent = '';
}

function values() {
  const data = Object.fromEntries(new FormData(form));
  data.allow_self_signed = form.elements.allow_self_signed.checked;
  if (editing) {
    data.id = editing.id;
    if (editing.kind === data.kind) {
      for (const key of ['key','username','password']) if (!data[key]) delete data[key];
    }
  }
  return data;
}

$('#kind').onchange = fields;
$('#close').onclick = () => editor.close();
$('#test').onclick = async () => {
  if (!form.reportValidity()) return;
  const status = $('#test-result');
  status.textContent = 'Checking connection…';
  $('#test').disabled = true;
  try {
    const result = await api('test', values());
    status.textContent = result.error || 'Connected. ' + Object.entries(result.metrics).map(pair => pair.join(' · ')).join('   ');
  } catch (error) {
    status.textContent = error.message;
  } finally {
    $('#test').disabled = false;
  }
};
form.onsubmit = async event => {
  event.preventDefault();
  try {
    await api('save', values());
    editor.close();
    await refresh(true);
  } catch (error) {
    $('#test-result').textContent = error.message;
  }
};

$('#add').onclick = () => edit();
$('#manage').onclick = () => { state.manage = !state.manage; render(); };
$('#filter').oninput = render;

let refreshing = false;
async function refresh(force = false) {
  if (!state.session || (refreshing && !force)) return;
  refreshing = true;
  try {
    const data = await api('dashboard');
    const unchanged = JSON.stringify(state.services.map(({snapshot, ...service}) => [service, snapshot.status, snapshot.error, snapshot.metrics])) ===
      JSON.stringify(data.services.map(({snapshot, ...service}) => [service, snapshot.status, snapshot.error, snapshot.metrics]));
    state.catalog = data.catalog;
    state.services = data.services;
    if (force || !unchanged) render();
  } catch (error) {
    $('#notice').textContent = error.message;
  } finally {
    refreshing = false;
  }
}

async function showSession() {
  const session = await api('session');
  state.session = session.authenticated;
  state.passwordless = session.passwordless;
  $('#auth').hidden = state.session;
  $('#dashboard').hidden = !state.session;
  $('#actions').hidden = !state.session;
  $('#auth-title').textContent = session.configured ? 'Sign in to LabLoom' : 'Set up LabLoom';
  $('#auth-submit').textContent = session.configured ? 'Sign in' : 'Set password';
  $('#skip-password').hidden = session.configured;
  const password = $('#auth-form').elements.password;
  password.autocomplete = session.configured ? 'current-password' : 'new-password';
  password.minLength = session.configured ? 1 : 12;
  $('#auth-form').onsubmit = async event => {
    event.preventDefault();
    try {
      await api(session.configured ? 'login' : 'setup', {password: password.value});
      password.value = '';
      $('#notice').textContent = '';
      await showSession();
    } catch (error) {
      $('#notice').textContent = error.message;
    }
  };
  if (state.session) await refresh(true);
}

async function changeAccess(action, data) {
  try {
    await api(action, data);
    $('#notice').textContent = '';
    state.manage = false;
    await showSession();
  } catch (error) {
    $('#notice').textContent = error.message;
  }
}

$('#skip-password').onclick = () => changeAccess('setup', {passwordless: true});
$('#cancel-password').onclick = () => $('#password-editor').close();
$('#password-form').onsubmit = async event => {
  event.preventDefault();
  try {
    await api('password', {password: event.currentTarget.elements.password.value});
    $('#password-form').reset();
    $('#password-editor').close();
    state.manage = false;
    await showSession();
  } catch (error) {
    $('#password-error').textContent = error.message;
  }
};
showSession().catch(error => { $('#notice').textContent = error.message; });
setInterval(refresh, 2000);
