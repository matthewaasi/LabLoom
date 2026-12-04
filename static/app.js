const $ = selector => document.querySelector(selector);
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};
const state = { services: [], catalog: {}, manage: false, session: false, historyEnabled: false, series: {}, seriesAt: 0 };
const editor = $('#editor');
const form = $('#integration-form');
const byName = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });
const defaults = {
  apcups: ['tcp', 3551], audiobookshelf: ['http', 13378], deluge: ['http', 8112],
  immich: ['http', 2283], jellyfin: ['http', 8096], lidarr: ['http', 8686], plex: ['http', 32400],
  qbittorrent: ['http', 8080], radarr: ['http', 7878], sabnzbd: ['http', 8080], slskd: ['http', 5030],
  sonarr: ['http', 8989], unifi: ['https', 443]
};
// Integrations that sign in to a cloud account instead of a service address.
const cloudKinds = ['emporia_vue', 'emporia_evse'];
const helpText = {
  unraid: 'Reads CPU, RAM, and Intel graphics metrics from the Unraid host collector. Mount its output at /host-stats.',
  emporia_vue: 'Reads whole-home power and circuit breakdown from the Emporia cloud with your Emporia account sign-in.',
  emporia_evse: 'Reads charger status and charging sessions from the Emporia cloud with your Emporia account sign-in.'
};

function suggestedAddress(kind) {
  const endpoint = defaults[kind];
  if (!endpoint) return '';
  const [scheme, port] = endpoint;
  return scheme + '://' + window.location.hostname + ':' + port;
}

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
  if (state.manage && !state.dashboardOrder && matches.length) {
    const grid = element('div', undefined, 'grid');
    grid.append(...matches.sort((a, b) => byName.compare(a.name, b.name)).map(card));
    nodes.push(grid);
  } else for (const group of new Set(matches.map(service => service.group))) {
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
  $('#page-title').textContent = state.manage ? 'Integrations' : 'Overview';
  if (state.manage) {
    const actions = element('div', undefined, 'manage-footer');
    if (state.services.length > 1) {
      actions.append(button(state.dashboardOrder ? 'Sort integrations A–Z' : 'Edit dashboard order', () => {
        state.dashboardOrder = !state.dashboardOrder;
        render();
      }));
    }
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

function sparkline(points) {
  const width = 120, height = 26;
  const values = points.map(point => point[1]);
  let low = Math.min(...values), high = Math.max(...values);
  if (high === low) high = low + 1;
  const start = points[0][0], end = points[points.length - 1][0] || start + 1;
  const coords = points.map(([stamp, value]) =>
    `${(((stamp - start) / (end - start)) * width).toFixed(1)},${(height - 2 - ((value - low) / (high - low)) * (height - 4)).toFixed(1)}`);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  svg.setAttribute('class', 'spark');
  svg.setAttribute('aria-hidden', 'true');
  const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
  line.setAttribute('points', coords.join(' '));
  const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
  const format = value => value >= 100 ? Math.round(value) : Number(value.toFixed(1));
  title.textContent = `Last 24h · ${format(low)} – ${format(high)}`;
  svg.append(title, line);
  return svg;
}

function attention(service) {
  const field = (state.metrics?.[service.kind] || []).find(item => item.id === 'imports');
  const value = field && service.snapshot.metrics?.[field.label];
  return typeof value === 'number' && value > 0;
}

function card(service) {
  const result = service.snapshot;
  const article = element('article', undefined, 'card' + (attention(service) ? ' attention' : ''));
  const top = element('div', undefined, 'card-head');
  if (defaults[service.kind] || cloudKinds.includes(service.kind)) {
    const icon = element('img', undefined, 'badge service-icon');
    icon.alt = '';
    const vector = ['jellyfin', 'sabnzbd', ...cloudKinds].includes(service.kind);
    icon.src = '/icons/' + service.kind + (vector ? '.svg' : '.png');
    top.append(icon);
  } else {
    const badge = element('span', service.kind === 'unraid' ? '▦' : '↗', 'badge');
    badge.setAttribute('aria-hidden', 'true');
    top.append(badge);
  }
  const title = element(/^https?:/.test(service.url) ? 'a' : 'span', service.name, 'card-name');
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
  const notes = result.notes || {};
  for (const [name, value] of Object.entries(result.metrics || {})) {
    const metric = element('div');
    const summary = element('dd');
    if (Array.isArray(value) && value.length) {
      metric.className = 'metric-rows';
      const list = element('ul');
      list.append(...value.map(row => element('li', row)));
      summary.append(list);
    } else if (value === null || value === undefined) {
      metric.className = 'metric-unavailable';
      summary.textContent = notes[name] ? `Unavailable — ${notes[name]}` : 'Unavailable';
    } else {
      summary.textContent = Array.isArray(value) ? 'None' : value;
    }
    const metricId = (state.metrics?.[service.kind] || []).find(item => item.label === name)?.id;
    const points = state.series[service.id]?.[metricId];
    if (points && points.length > 1) summary.append(sparkline(points));
    metric.append(element('dt', name), summary);
    metrics.append(metric);
  }
  if (metrics.children.length) article.append(metrics);
  if (state.manage) {
    const actions = element('div', undefined, 'card-actions');
    actions.append(button('Edit', () => edit(service)));
    if (state.dashboardOrder) actions.append(
      button('Earlier', () => update('move', {id:service.id, direction:'up'})),
      button('Later', () => update('move', {id:service.id, direction:'down'})));
    actions.append(button('Remove', () => {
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
let previousSuggestion;
function edit(service) {
  editing = service;
  form.reset();
  $('#editor-title').textContent = service ? 'Edit integration' : 'Add integration';
  previousSuggestion = '';
  $('#kind').replaceChildren(...Object.entries(state.catalog)
    .sort(([, [first]], [, [second]]) => byName.compare(first, second))
    .map(([kind, [name]]) => {
    const item = element('option', name);
    item.value = kind;
    return item;
  }));
  $('#sections').replaceChildren(...[...new Set(state.services.map(item => item.group))]
    .sort(byName.compare).map(section => {
      const option = element('option');
      option.value = section;
      return option;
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
  const suggestion = suggestedAddress(kind);
  const address = form.elements.url;
  const localHost = kind === 'unraid' || cloudKinds.includes(kind);
  address.required = !localHost;
  address.disabled = localHost;
  $('#address-field').hidden = localHost;
  $('#tls-field').hidden = localHost;
  $('#host-help').textContent = helpText[kind] || '';
  $('#host-help').hidden = !helpText[kind];
  if (!editing && (!address.value.trim() || address.value === previousSuggestion)) address.value = suggestion;
  address.placeholder = suggestion || 'https://example.com';
  previousSuggestion = suggestion;
  const labels = {key:'API key or token', username:'Username', password:'Password', email:'Emporia account email',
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
  $('#integration-options').replaceChildren(...(state.options[kind] || []).map(([field, title]) => {
    const label = element('label', title, field === 'viewer_details' ? 'check' : undefined);
    if (field === 'rate_unit') {
      const select = element('select');
      select.name = field;
      for (const unit of ['Mbps', 'MiB/s']) {
        const option = element('option', unit);
        option.value = unit;
        select.append(option);
      }
      select.value = (editing?.kind === kind && editing[field]) || 'Mbps';
      label.append(select);
      return label;
    }
    const input = element('input');
    input.name = field;
    input.type = field === 'viewer_details' ? 'checkbox' : field === 'local_password' ? 'password' : 'text';
    if (field === 'viewer_details') input.checked = editing?.kind === kind && editing[field] === true;
    else if (editing?.kind === kind && field.startsWith('local_')) input.placeholder = 'Leave blank to keep existing';
    else if (editing?.kind === kind) input.value = editing[field] || '';
    if (field === 'library_id') {
      input.setAttribute('list', 'library-options');
      input.placeholder = 'First available library';
      const choices = element('datalist');
      choices.id = 'library-options';
      label.append(input, choices);
      return label;
    }
    label.append(input);
    return label;
  }));
  const saved = editing?.kind === kind ? editing.metrics : undefined;
  $('#metric-fields').replaceChildren(...state.metrics[kind].map(metric => {
    const label = element('label', undefined, 'check');
    const input = element('input');
    input.type = 'checkbox';
    input.name = 'metric';
    input.value = metric.id;
    input.checked = saved ? saved.includes(metric.id) : metric.default;
    label.append(input, document.createTextNode(metric.label));
    return label;
  }));
  if (editing?.kind === kind) showLibraries(editing.snapshot.options?.libraries);
  $('#test-result').textContent = '';
}

function showLibraries(libraries = []) {
  const options = $('#library-options');
  if (!options) return;
  options.replaceChildren(...libraries.map(library => {
    const option = element('option', library.name);
    option.value = library.id;
    return option;
  }));
}

function values() {
  const submitted = new FormData(form);
  const data = Object.fromEntries(submitted);
  delete data.metric;
  data.metrics = submitted.getAll('metric');
  if (form.elements.viewer_details) data.viewer_details = form.elements.viewer_details.checked;
  data.allow_self_signed = form.elements.allow_self_signed.checked;
  if (editing) {
    data.id = editing.id;
    if (editing.kind === data.kind) {
      for (const key of ['key','username','password','email','local_username','local_password']) if (!data[key]) delete data[key];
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
    showLibraries(result.options?.libraries);
    const metrics = Object.entries(result.metrics || {});
    const unavailable = metrics.filter(([, value]) => value === null);
    let text = result.error || (metrics.length ? `Connected. ${metrics.length - unavailable.length} of ${metrics.length} selected metrics available.` : 'Connected.');
    if (!result.error && unavailable.length) {
      text += ' Unavailable: ' + unavailable
        .map(([name]) => `${name}${result.notes?.[name] ? ` (${result.notes[name]})` : ''}`).join('; ');
    }
    status.textContent = text;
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
$('#manage').onclick = () => { state.manage = !state.manage; state.dashboardOrder = false; render(); };
$('#filter').oninput = render;

const settingsEditor = $('#settings-editor');
const pollForm = $('#settings-form');
const pollFields = $('#poll-fields');
const settingsStatus = $('#settings-status');
const saveSettings = $('#save-settings');

$('#settings').onclick = async () => {
  pollFields.replaceChildren();
  settingsStatus.textContent = 'Loading settings…';
  saveSettings.disabled = true;
  settingsEditor.showModal();
  try {
    const data = await api('settings');
    const kinds = Object.keys(data.defaults).sort((a, b) => byName.compare(state.catalog[a]?.[0] || a, state.catalog[b]?.[0] || b));
    pollFields.replaceChildren(...kinds.map(kind => {
      const label = element('label', state.catalog[kind]?.[0] || kind);
      const input = element('input');
      input.name = kind;
      input.type = 'number';
      input.min = data.min;
      input.max = data.max;
      input.step = '1';
      input.value = data.poll_intervals[kind] ?? '';
      input.placeholder = `Default ${data.defaults[kind]}s`;
      label.append(input);
      return label;
    }));
    const daysLabel = element('label', 'History retention (days)');
    const daysInput = element('input');
    daysInput.name = 'history_days';
    daysInput.type = 'number';
    daysInput.min = data.history.min_days;
    daysInput.max = data.history.max_days;
    daysInput.step = '1';
    daysInput.value = data.history_days ?? '';
    daysInput.placeholder = `Default ${data.history.default_days}`;
    daysLabel.append(daysInput);
    pollFields.append(daysLabel, element('p', data.history.error || (data.history.configured
      ? data.history.connected ? 'Postgres history is connected.' : 'Postgres history is configured but not connected yet.'
      : 'Set LABLOOM_PG_* environment variables on the container to store metric history in Postgres.'), 'field-help'));
    settingsStatus.textContent = '';
    saveSettings.disabled = false;
  } catch (error) {
    settingsStatus.textContent = error.message;
  }
};
$('#close-settings').onclick = () => settingsEditor.close();
$('#reset-polling').onclick = () => {
  for (const input of pollFields.querySelectorAll('input')) input.value = '';
};
pollForm.onsubmit = async event => {
  event.preventDefault();
  if (saveSettings.disabled) return;
  saveSettings.disabled = true;
  settingsStatus.textContent = 'Saving settings…';
  const submitted = [...new FormData(pollForm)];
  const intervals = Object.fromEntries(submitted
    .filter(([key, value]) => key !== 'history_days' && value !== '').map(([kind, value]) => [kind, Number(value)]));
  const payload = {poll_intervals: intervals};
  const days = submitted.find(([key]) => key === 'history_days')?.[1];
  if (days) payload.history_days = Number(days);
  try {
    await api('settings', payload);
    settingsEditor.close();
    await refresh(true);
  } catch (error) {
    settingsStatus.textContent = error.message;
  } finally {
    saveSettings.disabled = false;
  }
};

let seriesBusy = false;
async function loadSeries(force = false) {
  if (!state.historyEnabled || seriesBusy) return;
  const targets = state.services.filter(service => service.snapshot.status === 'online');
  const stale = force || Date.now() - state.seriesAt > 60_000;
  if (!stale && targets.every(service => state.series[service.id])) return;
  seriesBusy = true;
  try {
    for (const service of targets) {
      if (!force && state.series[service.id]) continue;
      const data = await api('history?id=' + encodeURIComponent(service.id) + '&hours=24');
      state.series[service.id] = data.series || {};
    }
    state.seriesAt = Date.now();
    render();
  } catch {
    /* History is cosmetic; the next refresh cycle retries. */
  } finally {
    seriesBusy = false;
  }
}

let refreshing = false;
async function refresh(force = false) {
  if (!state.session || (refreshing && !force)) return;
  refreshing = true;
  try {
    const data = await api('dashboard');
    const unchanged = JSON.stringify(state.services.map(({snapshot, ...service}) => [service, snapshot.status, snapshot.error, snapshot.metrics, snapshot.notes])) ===
      JSON.stringify(data.services.map(({snapshot, ...service}) => [service, snapshot.status, snapshot.error, snapshot.metrics, snapshot.notes]));
    state.catalog = data.catalog;
    state.metrics = data.metrics;
    state.options = data.options;
    state.services = data.services;
    state.historyEnabled = !!data.history_enabled;
    if (force || !unchanged) render();
    loadSeries(force);
  } catch (error) {
    $('#notice').textContent = error.message;
  } finally {
    refreshing = false;
  }
}

async function loadVersion() {
  try {
    const data = await api('version');
    $('#version').textContent = 'v' + data.version;
  } catch {
    /* Version is a cosmetic detail; the footer brand still shows. */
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
loadVersion();
showSession().catch(error => { $('#notice').textContent = error.message; });
setInterval(refresh, 2000);
