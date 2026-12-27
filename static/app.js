const $ = selector => document.querySelector(selector);
const element = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};
const state = { services: [], catalog: {}, manage: false, session: false, historyEnabled: false, series: {}, seriesAt: {}, sessionEpoch: 0, view: 'overview', updates: null, collapsedGroups: new Set() };
const COLLAPSED_GROUPS_KEY = 'labloom:collapsed-groups';
// Collapsed groups live in state (not the DOM) because render() rebuilds #groups
// on every poll; they are also kept in localStorage so a reload restores them.
function loadCollapsedGroups() {
  try {
    if (typeof localStorage === 'undefined') return;
    const saved = JSON.parse(localStorage.getItem(COLLAPSED_GROUPS_KEY) || '[]');
    if (Array.isArray(saved)) state.collapsedGroups = new Set(saved.filter(value => typeof value === 'string'));
  } catch { /* storage unavailable: start with every group expanded */ }
}
function saveCollapsedGroups() {
  try {
    if (typeof localStorage !== 'undefined') localStorage.setItem(COLLAPSED_GROUPS_KEY, JSON.stringify([...state.collapsedGroups]));
  } catch { /* storage unavailable: the in-memory set still survives re-renders */ }
}
// Shared animation guards: every graph animation pauses for reduced-motion
// users and degrades to a static render when requestAnimationFrame is absent.
const reducedMotion = () => typeof matchMedia !== 'undefined' && matchMedia('(prefers-reduced-motion: reduce)').matches;
const hasAnimationFrame = () => typeof requestAnimationFrame === 'function';

function isGroupCollapsed(group) {
  return state.collapsedGroups.has(group);
}
function toggleGroup(group) {
  if (state.collapsedGroups.has(group)) state.collapsedGroups.delete(group);
  else state.collapsedGroups.add(group);
  saveCollapsedGroups();
  render();
}
const editor = $('#editor');
const form = $('#integration-form');
const byName = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });
const defaults = {
  apcups: ['tcp', 3551], audiobookshelf: ['http', 13378], deluge: ['http', 8112],
  immich: ['http', 2283], jellyfin: ['http', 8096], lidarr: ['http', 8686], plex: ['http', 32400],
  qbittorrent: ['http', 8080], radarr: ['http', 7878], sabnzbd: ['http', 8080], seerr: ['http', 5055],
  slskd: ['http', 5030], sonarr: ['http', 8989], unifi: ['https', 443], unifi_protect_sensors: ['https', 443]
};
// Integrations that sign in to a cloud account instead of a service address.
const cloudKinds = ['emporia_vue', 'emporia_evse', 'ecovacs'];
const EMPORIA_LABELS = {emporia_vue: 'Emporia Vue', emporia_evse: 'Emporia EV Charger'};
// Every plottable Unraid Host card metric can ride the banner; '%' graphs keep a fixed
// 0–100 scale while 'GiB' graphs scale against the host's total memory.
const BANNER_LABELS = [['cpu', 'CPU usage', '%'], ['ram', 'RAM used', 'GiB'], ['ram_available', 'RAM available', 'GiB'],
  ['video', 'Intel iGPU Video', '%'], ['render', 'Intel iGPU Render/3D', '%'], ['copy', 'Intel iGPU Copy', '%'],
  ['enhance', 'Intel iGPU Video Enhance', '%']];
const PALETTE = ['#a8b3ff', '#5ee08a', '#ffd54a', '#ff8a65', '#4dd0e1', '#f06292', '#aed581', '#ba68c8', '#fff176', '#7986cb'];
const helpText = {
  unraid: 'Reads CPU, RAM, and Intel graphics metrics from the Unraid host collector. Mount its output at /host-stats.',
  unifi_protect_sensors: 'Reads USL-Environmental sensors adopted in UniFi Protect through a SuperLink gateway. Use a local Protect Integration API key.',
  emporia_vue: 'Reads whole-home power and circuit breakdown from the Emporia cloud with your Emporia account sign-in.',
  emporia_evse: 'Reads charger status and charging sessions from the Emporia cloud with your Emporia account sign-in.',
  ecovacs: 'DEEBOT T90 Pro Omni (firmware 1.10x) through the Ecovacs cloud. One persistent session per account; controls use clean_V2. Credentials are stored like Emporia account credentials.'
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
  // 15s timeout; duplicate polls are already de-duplicated by the refreshing /
  // loadingSeries guards and stale results are discarded by request counters.
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), 15_000);
  let response;
  try {
    response = await fetch('/api/' + path, {...options, signal: controller.signal});
  } finally {
    clearTimeout(timer);
  }
  let data = null;
  try {
    const text = await response.text();
    if (text) data = JSON.parse(text);
  } catch { /* non-JSON body: fall through to the status-based error below */ }
  if (!response.ok) {
    if (response.status === 401 && state.session) showSession();
    throw new Error((data && typeof data === 'object' && data.error) || response.statusText || 'Request failed');
  }
  return data ?? {};
}

// The integration catalog, metric specs, and option definitions never change while
// the server runs, so they are fetched once instead of riding every two-second poll.
let configPromise = null;
function loadConfig() {
  if (!configPromise) {
    configPromise = api('config').then(data => {
      state.catalog = data.catalog;
      state.metrics = data.metrics;
      state.options = data.options;
      return data;
    }).catch(error => {
      configPromise = null; // a failed fetch retries on the next poll
      throw error;
    });
  }
  return configPromise;
}

function button(label, callback) {
  const node = element('button', label);
  node.type = 'button';
  node.onclick = callback;
  return node;
}

// Cards are the dashboard's heaviest DOM (metric lists, sparklines). A card is
// rebuilt only when its own content changes, so a poll that updates one rate
// no longer tears down and recreates every card on the page.
const cardCache = new Map();
function cardSig(service) {
  const {snapshot: result, ...record} = service;
  return JSON.stringify([record, result?.status, result?.error, result?.metrics, result?.notes,
    result?.options, state.manage, !!state.dashboardOrder, state.series[service.id] || null]);
}
function recycle(service) {
  const sig = cardSig(service);
  const entry = cardCache.get(service.id);
  if (entry && entry.sig === sig) return entry.node;
  const node = card(service);
  cardCache.set(service.id, {sig, node});
  return node;
}

function render() {
  const container = $('#groups');
  const term = $('#filter').value.toLowerCase().trim();
  const matches = state.services.filter(service =>
    [service.name, service.group, state.catalog[service.kind]?.[0] || ''].some(value => value.toLowerCase().includes(term)));
  const online = state.services.filter(service => service.snapshot?.status === 'online').length;
  const errors = state.services.filter(service => service.snapshot?.status === 'error').length;
  const summary = $('#summary');
  if (state.services.length) {
    summary.innerHTML = `<span class="summary-ok">${online} online</span>${errors ? ` · <span class="summary-warn">${errors} need attention</span>` : ''} · ${state.services.length} configured`;
  } else {
    summary.textContent = 'Your homelab at a glance';
  }
  const nodes = [];
  for (const [index, group] of [...new Set(matches.map(service => service.group))].entries()) {
    // A filter search always shows its matches, even in a collapsed group.
    const collapsed = !term && isGroupCollapsed(group);
    const section = element('section', undefined, 'group');
    section.classList.toggle('collapsed', collapsed);
    const heading = element('h2', undefined, 'group-title');
    const gridId = 'group-grid-' + index;
    const toggle = element('button', undefined, 'group-toggle');
    toggle.type = 'button';
    toggle.setAttribute('aria-expanded', String(!collapsed));
    toggle.setAttribute('aria-controls', gridId);
    toggle.setAttribute('aria-label', 'Toggle ' + group + ' section');
    toggle.onclick = () => toggleGroup(group);
    toggle.append(element('span', '▾', 'group-chevron'), document.createTextNode(group.toUpperCase()), element('span', String(matches.filter(item => item.group === group).length), 'count'));
    heading.append(toggle);
    section.append(heading);
    const grid = element('div', undefined, 'grid');
    grid.id = gridId;
    grid.hidden = collapsed;
    const siblings = matches.filter(item => item.group === group);
    siblings.forEach((service, index) => {
      const node = recycle(service);
      if (state.manage && state.dashboardOrder) {
        for (const [direction, offset] of [['up', -1], ['down', 1]]) {
          const move = node.querySelector('[data-move="' + direction + '"]');
          const adjacent = siblings[index + offset];
          move.disabled = !adjacent;
          move.onclick = () => update('move', {id: service.id, direction, adjacent_id: adjacent.id});
        }
      }
      grid.append(node);
    });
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
  const manageButton = $('#manage');
  if (manageButton.lastChild) manageButton.lastChild.textContent = state.manage ? ' Done' : ' Manage';
  else manageButton.textContent = state.manage ? 'Done' : 'Manage';
  $('#page-title').textContent = state.manage ? 'Integrations' : 'Overview';
  if (state.manage) {
    const actions = element('div', undefined, 'manage-footer');
    if (state.services.length > 1) {
      actions.append(button(state.dashboardOrder ? 'Finish reordering' : 'Edit dashboard order', () => {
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
  const live = new Set(state.services.map(item => item.id));
  for (const id of [...cardCache.keys()]) if (!live.has(id)) cardCache.delete(id);
  // Sparkline data for removed integrations would otherwise linger in state forever.
  for (const id of Object.keys(state.seriesAt)) {
    if (!live.has(id)) {
      delete state.series[id];
      delete state.seriesAt[id];
    }
  }
  for (const key of [...animatedSparklines]) if (!live.has(key.split(':')[0])) animatedSparklines.delete(key);
}

// Sparklines draw on only the first time a given metric appears; later
// refreshes rebuild the card with the final shape, so updates never replay
// the entrance animation.
const animatedSparklines = new Set();
function sparkline(points, key) {
  const width = 120, height = 26, gutter = 30;
  const values = points.map(point => point[1]);
  let low = Math.min(...values), high = Math.max(...values);
  if (high === low) high = low + 1;
  const start = points[0][0], end = points[points.length - 1][0] || start + 1;
  const coords = points.map(([stamp, value]) =>
    `${(gutter + ((stamp - start) / (end - start)) * width).toFixed(1)},${(height - 2 - ((value - low) / (high - low)) * (height - 4)).toFixed(1)}`);
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', `0 0 ${gutter + width} ${height}`);
  svg.setAttribute('class', 'spark');
  svg.setAttribute('aria-hidden', 'true');
  const format = value => value >= 100 ? Math.round(value) : Number(value.toFixed(1));
  // The Y axis states the plotted range: the highest sample at the top, the lowest at the
  // bottom, right-aligned in the gutter beside the line.
  for (const [value, y] of [[high, 8], [low, height - 1]]) {
    const label = document.createElementNS('http://www.w3.org/2000/svg', 'text');
    label.setAttribute('x', gutter - 3);
    label.setAttribute('y', y);
    label.setAttribute('text-anchor', 'end');
    label.textContent = format(value);
    svg.append(label);
  }
  const line = document.createElementNS('http://www.w3.org/2000/svg', 'polyline');
  line.setAttribute('points', coords.join(' '));
  if (key && !animatedSparklines.has(key) && !reducedMotion() && typeof line.getTotalLength === 'function') {
    animatedSparklines.add(key);
    try {
      const length = line.getTotalLength();
      line.style.strokeDasharray = String(length);
      line.style.strokeDashoffset = String(length);
      line.classList.add('draw-on');
      if (hasAnimationFrame()) requestAnimationFrame(() => { line.style.strokeDashoffset = '0'; });
      else line.style.strokeDashoffset = '0';
    } catch { /* no geometry yet: leave the line fully drawn */ }
  }
  const title = document.createElementNS('http://www.w3.org/2000/svg', 'title');
  // Name the plotted window from the data itself so the label follows whatever
  // range the card requested (the live 15-minute window, not a hardcoded 24h).
  const spanMinutes = (points[points.length - 1][0] - points[0][0]) / 60;
  const windowLabel = spanMinutes >= 90 ? `Last ${(spanMinutes / 60).toFixed(1).replace(/\.0$/, '')}h`
    : spanMinutes >= 1 ? `Last ${Math.round(spanMinutes)}m` : 'Last minute';
  title.textContent = `${windowLabel} · ${format(low)} – ${format(high)}`;
  svg.append(title, line);
  return svg;
}

function attention(service) {
  const field = (state.metrics?.[service.kind] || []).find(item => item.id === 'imports');
  const value = field && service.snapshot.metrics?.[field.label];
  return typeof value === 'number' && value > 0;
}

const ECOVACS_SUCTIONS = ['quiet', 'normal', 'max', 'max_plus'];
const ECOVACS_WORK_MODES = ['vacuum_and_mop', 'vacuum', 'mop', 'mop_after_vacuum'];
const ECOVACS_WATER_PRESETS = [['Lowest', 10], ['Low', 20], ['Medium', 30], ['High', 40], ['Very high', 50]];
const ECOVACS_PASS_PRESETS = [['1 pass', 1], ['2 passes', 2], ['3 passes', 3]];
const ecovacsScenarios = {};

async function ecovacsAction(service, action, extra = {}) {
  try {
    const result = await api('ecovacs/action', {id: service.id, action, ...extra});
    if (result.error) throw new Error(result.error);
    $('#notice').textContent = result.message || 'Done.';
    await refresh(true);
    if (state.view === 'ecovacs') loadEcovacsPage().catch(() => {});
  } catch (error) {
    $('#notice').textContent = error.message;
  }
}

function ecovacsSelect(name, values, current) {
  const select = element('select');
  select.name = name;
  for (const value of values) {
    const option = element('option', ecovacsTitle(value));
    option.value = value;
    select.append(option);
  }
  if (current && values.includes(current)) select.value = current;
  return select;
}

function ecovacsNumber(name, min, max, placeholder) {
  const input = element('input');
  input.name = name;
  input.type = 'number';
  input.min = String(min);
  input.max = String(max);
  input.placeholder = placeholder;
  return input;
}

function ecovacsField(text, control) {
  const label = element('label', undefined, 'ecovacs-field');
  label.append(element('span', text), control);
  return label;
}

function ecovacsPresetControl(text, name, presets, min, max) {
  const select = element('select');
  select.name = name;
  const current = element('option', 'Use current');
  current.value = '';
  select.append(current);
  for (const [label, value] of presets) {
    const option = element('option', label === String(value) ? label : `${label} (${value})`);
    option.value = String(value);
    select.append(option);
  }
  const customOption = element('option', 'Custom…');
  customOption.value = 'custom';
  select.append(customOption);
  const custom = ecovacsNumber(name + '_custom', min, max, `${min}–${max}`);
  custom.hidden = true;
  select.onchange = () => {
    custom.hidden = select.value !== 'custom';
    if (!custom.hidden) custom.focus();
  };
  const label = element('label', undefined, 'ecovacs-field');
  label.append(element('span', text), select, custom);
  return {
    field: label,
    // undefined = leave the robot's current setting alone; null = invalid custom entry.
    getValue() {
      if (!select.value) return undefined;
      if (select.value !== 'custom') return Number(select.value);
      if (custom.value === '') return null;
      const value = Number(custom.value);
      return Number.isInteger(value) && min <= value && value <= max ? value : null;
    },
  };
}

async function loadEcovacsScenarios(service, container) {
  container.replaceChildren(element('p', 'Loading saved app scenarios…'));
  try {
    const result = await api('ecovacs/scenarios?id=' + encodeURIComponent(service.id));
    if (result.error) throw new Error(result.error);
    ecovacsScenarios[service.id] = result.scenarios || [];
  } catch (error) {
    container.replaceChildren(element('p', error.message));
    return;
  }
  renderEcovacsScenarios(service, container);
}

function renderEcovacsScenarios(service, container) {
  const scenarios = ecovacsScenarios[service.id] || [];
  container.replaceChildren(...(scenarios.length
    ? scenarios.map(scenario => button('Run: ' + scenario.name, () => ecovacsAction(service, 'scenario', {qcid: scenario.qcid})))
    : [element('p', 'No saved app scenarios found.')]));
}

function ecovacsControls(service, result) {
  const panel = element('div', undefined, 'ecovacs-controls');
  panel.append(element('h2', 'Controls'));
  if (result.status !== 'online') {
    panel.append(element('p', 'Controls appear once the robot answers. Use Test connection in Manage.'));
    return panel;
  }
  const quick = element('div', undefined, 'card-actions');
  quick.append(
    button('Start full clean', () => ecovacsAction(service, 'start')),
    button('Pause', () => ecovacsAction(service, 'pause')),
    button('Resume', () => ecovacsAction(service, 'resume')),
    button('Stop & dock', () => ecovacsAction(service, 'stop')),
    button('Dock', () => ecovacsAction(service, 'dock')));
  panel.append(quick);

  const rooms = result.options?.rooms || [];
  const roomForm = element('div', undefined, 'ecovacs-room-form');
  roomForm.append(element('strong', 'Clean selected rooms'));
  if (!rooms.length) {
    roomForm.append(element('p', 'No rooms reported yet. The room list fills in after a successful status check.'));
  } else {
    const checks = element('div', undefined, 'ecovacs-rooms');
    checks.append(...rooms.map(room => {
      const toggle = button(`${room.name} (${room.id})`, () => {
        toggle.setAttribute('aria-pressed', String(toggle.classList.toggle('selected')));
      });
      toggle.classList.add('ecovacs-room-toggle');
      toggle.dataset.roomId = String(room.id);
      toggle.setAttribute('aria-pressed', 'false');
      return toggle;
    }));
    roomForm.append(checks);
  }
  const suction = ecovacsSelect('suction', ECOVACS_SUCTIONS, result.options?.current_suction);
  const workMode = ecovacsSelect('work_mode', ECOVACS_WORK_MODES, result.options?.current_work_mode);
  const water = ecovacsPresetControl('Water', 'water', ECOVACS_WATER_PRESETS, 0, 50);
  const passes = ecovacsPresetControl('Passes', 'passes', ECOVACS_PASS_PRESETS, 1, 3);
  const settings = element('div', undefined, 'card-actions');
  settings.append(ecovacsField('Suction', suction), ecovacsField('Work mode', workMode),
    water.field, passes.field,
    button('Clean selected rooms', () => {
      const selected = [...roomForm.querySelectorAll('.ecovacs-rooms .ecovacs-room-toggle.selected')].map(toggle => toggle.dataset.roomId);
      if (!selected.length) {
        $('#notice').textContent = 'Choose at least one room first.';
        return;
      }
      const waterValue = water.getValue();
      if (waterValue === null) {
        $('#notice').textContent = 'Enter a Water value from 0 to 50 for Custom.';
        return;
      }
      const passesValue = passes.getValue();
      if (passesValue === null) {
        $('#notice').textContent = 'Enter a Passes value from 1 to 3 for Custom.';
        return;
      }
      ecovacsAction(service, 'clean_rooms', {rooms: selected, suction: suction.value, work_mode: workMode.value,
        ...(waterValue !== undefined ? {water: waterValue} : {}),
        ...(passesValue !== undefined ? {passes: passesValue} : {})});
    }));
  roomForm.append(settings);
  panel.append(roomForm);

  const dockBox = element('div', undefined, 'ecovacs-dock-controls');
  dockBox.append(element('strong', 'Dock Controls'));
  const station = element('div', undefined, 'card-actions');
  station.append(
    button('Empty dustbin', () => ecovacsAction(service, 'station', {station: 'empty'})),
    button('Wash mop', () => ecovacsAction(service, 'station', {station: 'wash_mop'})),
    button('Dry mop', () => ecovacsAction(service, 'station', {station: 'dry_mop'})));
  dockBox.append(station);
  panel.append(dockBox);

  const scenarioBox = element('div', undefined, 'ecovacs-scenarios');
  scenarioBox.append(element('strong', 'Saved app scenarios'));
  const scenarioList = element('div', undefined, 'card-actions');
  if (ecovacsScenarios[service.id]) renderEcovacsScenarios(service, scenarioList);
  else scenarioList.append(button('Load app scenarios', () => loadEcovacsScenarios(service, scenarioList)));
  scenarioBox.append(scenarioList);
  panel.append(scenarioBox);
  return panel;
}

const ECOVACS_SCHEDULE_DAYS = [['mon', 'Mon'], ['tue', 'Tue'], ['wed', 'Wed'], ['thu', 'Thu'],
  ['fri', 'Fri'], ['sat', 'Sat'], ['sun', 'Sun']];
const ECOVACS_SCHEDULE_ZONES = ['UTC', 'America/Chicago', 'America/New_York', 'America/Denver',
  'America/Los_Angeles', 'Europe/London', 'Europe/Berlin', 'Asia/Tokyo', 'Australia/Sydney'];
const ecovacsScheduleCache = {};
let ecovacsScheduleEditing = null; // schedule id, 'new', or null when the list is shown

function scheduleActionDescription(action) {
  if (!action) return '';
  const settings = [
    ...(action.suction ? [ecovacsTitle(action.suction)] : []),
    ...(action.work_mode ? [ecovacsTitle(action.work_mode)] : []),
    ...(action.water !== undefined ? [`water ${action.water}`] : []),
    ...(action.passes ? [`${action.passes} pass${action.passes > 1 ? 'es' : ''}`] : []),
  ].join(', ');
  if (action.kind === 'full') return 'Full clean' + (settings ? ` (${settings})` : '');
  if (action.kind === 'rooms') return `Clean ${action.rooms?.length || 0} room(s)` + (settings ? ` (${settings})` : '');
  if (action.kind === 'scenario') return `Saved scenario ${action.qcid}`;
  if (action.kind === 'dock') return 'Return to dock';
  return `Station: ${ecovacsTitle(action.station) || action.station}`;
}

function scheduleRunNow(service, schedule) {
  const action = schedule.action || {};
  if (action.kind === 'full') return ecovacsAction(service, 'start', {suction: action.suction, work_mode: action.work_mode, water: action.water, passes: action.passes});
  if (action.kind === 'rooms') return ecovacsAction(service, 'clean_rooms', {rooms: action.rooms || [], suction: action.suction, work_mode: action.work_mode, water: action.water, passes: action.passes});
  if (action.kind === 'scenario') return ecovacsAction(service, 'scenario', {qcid: action.qcid});
  if (action.kind === 'dock') return ecovacsAction(service, 'dock');
  return ecovacsAction(service, 'station', {station: action.station});
}

async function loadEcovacsSchedules(service) {
  if (!service || state.view !== 'ecovacs' || !state.session || ecovacsScheduleEditing) return;
  try {
    const result = await api('ecovacs/schedules?id=' + encodeURIComponent(service.id));
    if (result.error) throw new Error(result.error);
    ecovacsScheduleCache[service.id] = result.schedules || [];
  } catch (error) {
    const container = $('#ecovacs-schedules');
    if (container) container.replaceChildren(element('p', error.message));
    return;
  }
  renderEcovacsSchedules(service);
}

function renderEcovacsSchedules(service) {
  const container = $('#ecovacs-schedules');
  if (!container || state.view !== 'ecovacs') return;
  if (ecovacsScheduleEditing) {
    const editing = ecovacsScheduleEditing === 'new'
      ? null : (ecovacsScheduleCache[service.id] || []).find(item => item.id === ecovacsScheduleEditing);
    renderEcovacsScheduleEditor(service, editing);
    return;
  }
  const schedules = ecovacsScheduleCache[service.id] || [];
  const panel = element('div', undefined, 'ecovacs-schedules-panel');
  panel.append(element('h2', 'Schedules'));
  panel.append(element('p', 'Schedules made in the ECOVACS Home app run on the robot, but deebot-client can\'t read or edit them. Schedules below are managed by LabLoom and fire even with no browser open.'));
  const list = element('div', undefined, 'ecovacs-schedule-list');
  if (!schedules.length) list.append(element('p', 'No LabLoom schedules yet.'));
  for (const schedule of schedules) {
    const row = element('div', undefined, 'ecovacs-schedule-row');
    const summary = element('div', undefined, 'ecovacs-schedule-summary');
    summary.append(
      element('strong', schedule.name),
      element('span', `${(schedule.days || []).map(day => ECOVACS_SCHEDULE_DAYS.find(([key]) => key === day)?.[1] || day).join(' ') || '—'} · ${schedule.time} ${schedule.timezone || 'UTC'} · ${scheduleActionDescription(schedule.action)}`));
    const next = schedule.next ? new Date(schedule.next) : null;
    summary.append(element('span', schedule.enabled
      ? (next ? `Next: ${next.toLocaleString()}` : 'No upcoming run') : 'Paused'));
    if (schedule.last_error) summary.append(element('span', `Last run failed: ${schedule.last_error}`));
    else if (schedule.last_result) summary.append(element('span', `Last run: ${schedule.last_result}`));
    row.append(summary);
    const actions = element('div', undefined, 'card-actions');
    actions.append(
      button(schedule.enabled ? 'Pause' : 'Enable', async () => {
        try {
          const result = await api('ecovacs/schedules', {...schedule, enabled: !schedule.enabled});
          if (result.error) throw new Error(result.error);
          await loadEcovacsSchedules(service);
        } catch (error) { $('#notice').textContent = error.message; }
      }),
      button('Run now', () => scheduleRunNow(service, schedule)),
      button('Edit', () => { ecovacsScheduleEditing = schedule.id; renderEcovacsSchedules(service); }),
      button('Delete', async () => {
        if (!confirm(`Delete schedule “${schedule.name}”?`)) return;
        try {
          const result = await api('ecovacs/schedules', {action: 'delete', id: schedule.id});
          if (result.error) throw new Error(result.error);
          await loadEcovacsSchedules(service);
        } catch (error) { $('#notice').textContent = error.message; }
      }));
    row.append(actions);
    list.append(row);
  }
  panel.append(list, button('New schedule', () => { ecovacsScheduleEditing = 'new'; renderEcovacsSchedules(service); }));
  container.replaceChildren(panel);
}

function renderEcovacsScheduleEditor(service, existing) {
  const container = $('#ecovacs-schedules');
  if (!container) return;
  const form = element('form', undefined, 'ecovacs-schedule-form');
  const action = existing?.action || {};
  const nameInput = element('input');
  nameInput.value = existing?.name || '';
  nameInput.maxLength = 80;
  nameInput.placeholder = 'Schedule name';
  const enabledInput = element('input');
  enabledInput.type = 'checkbox';
  enabledInput.checked = existing ? existing.enabled !== false : true;
  form.append(
    ecovacsField('Name', nameInput),
    ecovacsField('Enabled', enabledInput));
  const dayToggles = element('div', undefined, 'ecovacs-rooms');
  const selectedDays = new Set(existing?.days || []);
  for (const [key, label] of ECOVACS_SCHEDULE_DAYS) {
    const toggle = button(label, () => {
      toggle.classList.toggle('selected', !toggle.classList.contains('selected'));
      toggle.setAttribute('aria-pressed', String(toggle.classList.contains('selected')));
    });
    toggle.classList.add('ecovacs-room-toggle');
    if (selectedDays.has(key)) {
      toggle.classList.add('selected');
      toggle.setAttribute('aria-pressed', 'true');
    } else toggle.setAttribute('aria-pressed', 'false');
    dayToggles.append(toggle);
  }
  const daysField = ecovacsField('Days', dayToggles);
  const timeInput = element('input');
  timeInput.type = 'time';
  timeInput.value = existing?.time || '08:30';
  const zones = [...ECOVACS_SCHEDULE_ZONES];
  try {
    const localZone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    if (localZone && !zones.includes(localZone)) zones.unshift(localZone);
  } catch { /* fall back to the preset list */ }
  if (existing?.timezone && !zones.includes(existing.timezone)) zones.push(existing.timezone);
  const zoneSelect = element('select');
  for (const zone of zones) {
    const option = element('option', zone);
    option.value = zone;
    zoneSelect.append(option);
  }
  zoneSelect.value = existing?.timezone || zones[0];
  form.append(daysField, ecovacsField('Time', timeInput), ecovacsField('Timezone', zoneSelect));
  const kindSelect = element('select');
  for (const [value, label] of [['full', 'Full clean'], ['rooms', 'Selected rooms'],
    ['scenario', 'Saved scenario'], ['dock', 'Dock'], ['station', 'Station action']]) {
    const option = element('option', label);
    option.value = value;
    kindSelect.append(option);
  }
  kindSelect.value = action.kind || 'full';
  const extras = element('div', undefined, 'card-actions');
  form.append(ecovacsField('Action', kindSelect), extras);
  const suction = ecovacsSelect('suction', ECOVACS_SUCTIONS, action.suction || '');
  const workMode = ecovacsSelect('work_mode', ECOVACS_WORK_MODES, action.work_mode || '');
  for (const [select, current] of [[suction, action.suction || ''], [workMode, action.work_mode || '']]) {
    const unset = element('option', 'Use current');
    unset.value = '';
    select.prepend(unset);
    select.value = current;
  }
  const water = ecovacsPresetControl('Water', 'water', ECOVACS_WATER_PRESETS, 0, 50);
  const passes = ecovacsPresetControl('Passes', 'passes', ECOVACS_PASS_PRESETS, 1, 3);
  const roomToggles = element('div', undefined, 'ecovacs-rooms');
  for (const room of ecovacsPage.rooms || []) {
    const toggle = button(`${room.name} (${room.id})`, () => {
      toggle.classList.toggle('selected', !toggle.classList.contains('selected'));
      toggle.setAttribute('aria-pressed', String(toggle.classList.contains('selected')));
    });
    toggle.dataset.roomId = String(room.id);
    toggle.classList.add('ecovacs-room-toggle');
    if ((action.rooms || []).map(String).includes(String(room.id))) {
      toggle.classList.add('selected');
      toggle.setAttribute('aria-pressed', 'true');
    } else toggle.setAttribute('aria-pressed', 'false');
    roomToggles.append(toggle);
  }
  const scenarioSelect = element('select');
  for (const scenario of ecovacsScenarios[service.id] || []) {
    const option = element('option', scenario.name);
    option.value = scenario.qcid;
    scenarioSelect.append(option);
  }
  if (action.qcid) scenarioSelect.value = action.qcid;
  const stationSelect = ecovacsSelect('station', ['empty', 'wash_mop', 'dry_mop'], action.station || 'empty');
  stationSelect.value = action.station || 'empty';
  const refreshExtras = () => {
    extras.replaceChildren();
    if (kindSelect.value === 'rooms') extras.append(roomToggles);
    if (kindSelect.value === 'scenario') {
      if ((ecovacsScenarios[service.id] || []).length) extras.append(ecovacsField('Scenario', scenarioSelect));
      else extras.append(button('Load saved scenarios', () => loadEcovacsScenarios(service, extras).then(() => renderEcovacsSchedules(service))));
    }
    if (kindSelect.value === 'station') extras.append(ecovacsField('Station action', stationSelect));
    if (kindSelect.value === 'full' || kindSelect.value === 'rooms') {
      extras.append(ecovacsField('Suction', suction), ecovacsField('Work mode', workMode),
        water.field, passes.field);
    }
  };
  kindSelect.onchange = refreshExtras;
  refreshExtras();
  const actions = element('div', undefined, 'card-actions');
  actions.append(button('Save schedule', async () => {
    const days = [...dayToggles.querySelectorAll('.ecovacs-room-toggle.selected')]
      .map(toggle => ECOVACS_SCHEDULE_DAYS.find(([, label]) => label === toggle.textContent)?.[0]).filter(Boolean);
    const built = {kind: kindSelect.value};
    if (kindSelect.value === 'full' || kindSelect.value === 'rooms') {
      if (suction.value) built.suction = suction.value;
      if (workMode.value) built.work_mode = workMode.value;
      const waterValue = water.getValue();
      if (waterValue === null) { $('#notice').textContent = 'Enter a Water value from 0 to 50 for Custom.'; return; }
      const passesValue = passes.getValue();
      if (passesValue === null) { $('#notice').textContent = 'Enter a Passes value from 1 to 3 for Custom.'; return; }
      if (waterValue !== undefined) built.water = waterValue;
      if (passesValue !== undefined) built.passes = passesValue;
    }
    if (kindSelect.value === 'rooms') {
      built.rooms = [...roomToggles.querySelectorAll('.ecovacs-room-toggle.selected')].map(toggle => toggle.dataset.roomId);
    }
    if (kindSelect.value === 'scenario') built.qcid = scenarioSelect.value;
    if (kindSelect.value === 'station') built.station = stationSelect.value;
    try {
      const result = await api('ecovacs/schedules', {
        ...(existing ? {id: existing.id} : {}),
        service_id: service.id,
        name: nameInput.value.trim(), enabled: enabledInput.checked,
        days, time: timeInput.value, timezone: zoneSelect.value, action: built,
      });
      if (result.error) throw new Error(result.error);
      ecovacsScheduleEditing = null;
      await loadEcovacsSchedules(service);
    } catch (error) { $('#notice').textContent = error.message; }
  }), button('Cancel', () => { ecovacsScheduleEditing = null; renderEcovacsSchedules(service); }));
  form.append(actions);
  form.onsubmit = event => event.preventDefault();
  container.replaceChildren(element('h2', existing ? 'Edit schedule' : 'New schedule'), form);
}

const ecovacsPage = {serviceId: null, timer: null, mapTimer: null, request: 0, mapInFlight: false, cleaning: false, rooms: []};

function ecovacsIsCleaning(value) {
  return value === 'CLEANING';
}

function stopEcovacsMapTimer() {
  if (ecovacsPage.mapTimer) {
    clearInterval(ecovacsPage.mapTimer);
    ecovacsPage.mapTimer = null;
  }
}

// The map is polled separately from the 20s status refresh so a map
// refresh never rebuilds (and wipes) the room-selection controls.
// Polling runs only while cleaning, every 5s, on the persistent session.
function syncEcovacsMapTimer() {
  if (state.view !== 'ecovacs' || !state.session || !ecovacsPage.cleaning) {
    stopEcovacsMapTimer();
    return;
  }
  if (ecovacsPage.mapTimer) return;
  ecovacsPage.mapTimer = setInterval(() => {
    if (state.view === 'ecovacs' && state.session && ecovacsPage.cleaning) {
      loadEcovacsMap({silent: true});
    }
  }, 5000);
}

function ecovacsService() {
  const list = state.services.filter(item => item.kind === 'ecovacs');
  return list.find(item => item.id === ecovacsPage.serviceId) || list[0] || null;
}

// Display-only Title Case for backend enum values (e.g. "IDLE" -> "Idle",
// "max_plus" -> "Max Plus"); the raw value is never sent back to the robot.
function ecovacsTitle(value) {
  if (typeof value !== 'string' || !value) return null;
  return value.replaceAll('_', ' ').split(' ')
    .map(word => word ? word[0].toUpperCase() + word.slice(1).toLowerCase() : word).join(' ');
}

function ecovacsDuration(seconds) {
  if (!Number.isFinite(seconds) || seconds < 0) return null;
  const hours = Math.floor(seconds / 3600);
  const minutes = Math.floor((seconds % 3600) / 60);
  return hours ? `${hours}h ${minutes}m` : `${minutes}m`;
}

function ecovacsSqft(area) {
  const value = Number(area);
  return Number.isFinite(value) ? `${Math.round(value * 10.7639).toLocaleString('en-US')} sq ft` : null;
}

function ecovacsStat(label, value) {
  const tile = element('div');
  tile.append(element('dt', label), element('dd', value ?? 'Unavailable'));
  return tile;
}

async function loadEcovacsPage() {
  const service = ecovacsService();
  if (!service || state.view !== 'ecovacs' || !state.session) return;
  // Schedules are local state: load them even if the robot does not answer.
  loadEcovacsSchedules(service).catch(() => {});
  const field = $('#ecovacs-device-field');
  const select = $('#ecovacs-device');
  const list = state.services.filter(item => item.kind === 'ecovacs');
  field.hidden = list.length < 2;
  select.replaceChildren(...list.map(item => {
    const option = element('option', item.name);
    option.value = item.id;
    return option;
  }));
  select.value = service.id;
  const request = ++ecovacsPage.request;
  try {
    const data = await api('ecovacs/page?id=' + encodeURIComponent(service.id));
    if (request !== ecovacsPage.request) return;
    if (data.error) throw new Error(data.error);
    renderEcovacsPage(service, data);
  } catch (error) {
    $('#ecovacs-summary').textContent = error.message;
  }
}

function renderEcovacsPage(service, data) {
  const stateData = data.state || {};
  $('#ecovacs-title').textContent = data.device?.name || service.name;
  $('#ecovacs-summary').textContent = [
    data.device?.class ? `Device class ${data.device.class}` : '',
    stateData.map_id ? `Map ${stateData.map_id}` : '',
    stateData.map_updated ? `Map updated ${stateData.map_updated}` : '',
  ].filter(Boolean).join(' · ');
  const last = stateData.last_clean || {};
  const totals = stateData.totals || {};
  const stats = element('dl', undefined, 'ecovacs-stats');
  stats.replaceChildren(
    ecovacsStat('State', ecovacsTitle(stateData.state)),
    ecovacsStat('Charge', Number.isFinite(stateData.battery) ? `${stateData.battery}%` : null),
    ecovacsStat('Station', ecovacsTitle(stateData.station)),
    ecovacsStat('Suction', ecovacsTitle(stateData.suction)),
    ecovacsStat('Cleaned', [last.area != null ? ecovacsSqft(last.area) : null, ecovacsDuration(last.time)].filter(Boolean).join(' · ') || null),
    ecovacsStat('Totals', [totals.cleanings != null ? `${totals.cleanings} cleanings` : null,
      totals.area != null ? ecovacsSqft(totals.area) : null, ecovacsDuration(totals.time)].filter(Boolean).join(' · ') || null),
    ecovacsStat('Error', stateData.error || 'None'));
  $('#ecovacs-stats').replaceChildren(stats);
  ecovacsPage.rooms = data.rooms || [];
  $('#ecovacs-controls').replaceChildren(ecovacsControls(service, {
    status: 'online',
    options: {rooms: data.rooms || [], current_suction: stateData.suction || '', current_work_mode: stateData.work_mode || ''},
  }));
  ecovacsPage.cleaning = ecovacsIsCleaning(stateData.state);
  syncEcovacsMapTimer();
}

async function loadEcovacsMap({silent = false} = {}) {
  const service = ecovacsService();
  const container = $('#ecovacs-map');
  if (!service || state.view !== 'ecovacs' || !state.session || ecovacsPage.mapInFlight) return;
  // Silent (polling) refreshes keep the last good map on screen instead
  // of flashing a loading / error placeholder every few seconds.
  if (!silent) container.replaceChildren(element('p', 'Loading map…'));
  ecovacsPage.mapInFlight = true;
  try {
    const data = await api('ecovacs/map?id=' + encodeURIComponent(service.id));
    if (data.error) throw new Error(data.error);
    if (data.svg) {
      container.innerHTML = data.svg;
      return;
    }
    if (!silent) container.replaceChildren(
      element('p', 'No map was returned for this device. The installed deebot-client may not accept this firmware’s map outline version; the room list below is what LabLoom can read reliably.'));
  } catch (error) {
    if (!silent) container.replaceChildren(element('p', error.message));
  } finally {
    ecovacsPage.mapInFlight = false;
  }
}

$('#ecovacs-refresh').onclick = () => { loadEcovacsPage().then(() => loadEcovacsMap()); };
$('#ecovacs-map-refresh').onclick = () => loadEcovacsMap();
$('#ecovacs-device').onchange = event => {
  ecovacsPage.serviceId = event.target.value || null;
  ecovacsPage.cleaning = false;
  ecovacsScheduleEditing = null;
  stopEcovacsMapTimer();
  loadEcovacsPage().then(() => loadEcovacsMap());
};

function card(service) {
  const result = service.snapshot || {};
  // Downloads group: green everything while something is actively downloading.
  const downloading = service.group === 'Downloads' && Number(result.metrics?.['Active downloads']) > 0;
  // slskd: cyan the card while any private message is unacknowledged.
  const unread = service.kind === 'slskd' && Number(result.metrics?.['Unread messages']) > 0;
  const article = element('article', undefined, 'card' + (attention(service) ? ' attention' : '') + (downloading ? ' downloads-active' : '') + (unread ? ' messages-active' : ''));
  const top = element('div', undefined, 'card-head');
  if (defaults[service.kind] || cloudKinds.includes(service.kind)) {
    const icon = element('img', undefined, 'badge service-icon');
    icon.alt = '';
    icon.loading = 'lazy'; // offscreen cards never fetch their icon until scrolled into view
    const vector = ['jellyfin', 'sabnzbd', 'seerr', ...cloudKinds].includes(service.kind);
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
  const status = {online:'Online', error:'Check setup', pending:'Checking'};
  top.append(element('span', status[result.status] || 'Checking', 'status ' + (result.status || 'pending')));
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
    if (points && points.length > 1) summary.append(sparkline(points, `${service.id}:${metricId || name}`));
    metric.append(element('dt', name), summary);
    metrics.append(metric);
  }
  if (metrics.children.length) article.append(metrics);
  // EcoVacs cards are status-only on the dashboard; all controls live on the
  // dedicated EcoVacs page (renderEcovacsPage), not on the card.
  if (state.manage) {
    const actions = element('div', undefined, 'card-actions');
    actions.append(button('Edit', () => edit(service)));
    if (state.dashboardOrder) {
      for (const [direction, label] of [['up', 'Earlier'], ['down', 'Later']]) {
        const move = button(label);
        move.dataset.move = direction;
        actions.append(move);
      }
    }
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
    for (const key of ['kind', 'name', 'group', 'url']) if (service[key] !== undefined) form.elements[key].value = service[key];
    if (service.allow_self_signed !== undefined) form.elements.allow_self_signed.checked = service.allow_self_signed;
  }
  fields();
  editor.showModal();
}

function fields() {
  const kind = $('#kind').value;
  const entry = state.catalog?.[kind];
  if (!entry) return;
  const [name, group, credentials] = entry;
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
  const labels = {key:'API key or token', username:'Username', password:'Password', email:'Account email',
    site_id:'UniFi site ID (optional)', device_id:'Device ID (optional)'};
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
  $('#integration-options').replaceChildren(...(state.options?.[kind] || []).map(([field, title]) => {
    const isCheckbox = field === 'viewer_details' || field.startsWith('show_');
    const label = element('label', title, isCheckbox ? 'check' : undefined);
    if (field === 'rate_unit' || field === 'temp_unit') {
      const select = element('select');
      select.name = field;
      for (const unit of field === 'rate_unit' ? ['Mbps', 'MiB/s'] : ['°F', '°C']) {
        const option = element('option', unit);
        option.value = unit;
        select.append(option);
      }
      select.value = (editing?.kind === kind && editing[field]) || (field === 'rate_unit' ? 'Mbps' : '°F');
      label.append(select);
      return label;
    }
    const input = element('input');
    input.name = field;
    input.type = isCheckbox ? 'checkbox' : field === 'local_password' ? 'password' : 'text';
    if (field === 'viewer_details') input.checked = editing?.kind === kind && editing[field] === true;
    else if (field.startsWith('show_')) input.checked = !(editing?.kind === kind && editing[field] === false);
    else if (editing?.kind === kind && field.startsWith('local_')) input.placeholder = 'Leave blank to keep existing';
    else if (editing?.kind === kind) input.value = editing[field] || '';
    if (field === 'sensor_names') input.placeholder = 'Blank shows all sensors';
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
  $('#metric-fields').replaceChildren(...(state.metrics?.[kind] || []).map(metric => {
    const label = element('label', undefined, 'check');
    const input = element('input');
    input.type = 'checkbox';
    input.name = 'metric';
    input.value = metric.id;
    input.checked = saved ? saved.includes(metric.id) : metric.default;
    label.append(input, document.createTextNode(metric.label));
    return label;
  }));
  if (editing?.kind === kind) showLibraries(editing.snapshot?.options?.libraries);
  $('#test-result').textContent = '';
  $('#ecovacs-verify').hidden = true;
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
  for (const el of form.elements) {
    if (el.type === 'checkbox' && (el.name === 'viewer_details' || el.name.startsWith('show_'))) data[el.name] = el.checked;
  }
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
async function runTest() {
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
    $('#ecovacs-verify').hidden = !(result.verification_required && $('#kind').value === 'ecovacs');
  } catch (error) {
    status.textContent = error.message;
  } finally {
    $('#test').disabled = false;
  }
}
$('#test').onclick = runTest;
$('#verify-request').onclick = async () => {
  const status = $('#test-result');
  status.textContent = 'Requesting a verification code…';
  try {
    const result = await api('ecovacs/verify', {action: 'request', ...values()});
    if (result.error) throw new Error(result.error);
    status.textContent = result.message || 'Verification code sent. Check your email.';
  } catch (error) {
    status.textContent = error.message;
  }
};
$('#verify-submit').onclick = async () => {
  const status = $('#test-result');
  status.textContent = 'Verifying…';
  try {
    const result = await api('ecovacs/verify', {action: 'verify', code: $('#verify-code').value, ...values()});
    if (result.error) throw new Error(result.error);
    status.textContent = result.message || 'Device verified.';
    $('#ecovacs-verify').hidden = true;
    await runTest();
  } catch (error) {
    status.textContent = error.message;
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
$('#manage').onclick = () => { state.manage = !state.manage; state.dashboardOrder = false; setView('overview'); };
$('#filter').oninput = render;

const settingsEditor = $('#settings-editor');
const pollForm = $('#settings-form');
const pollFields = $('#poll-fields');
const historyFields = $('#history-fields');
const bannerFields = $('#banner-fields');
const settingsStatus = $('#settings-status');
const saveSettings = $('#save-settings');

$('#settings').onclick = async () => {
  pollFields.replaceChildren();
  historyFields.replaceChildren();
  bannerFields.replaceChildren();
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
    historyFields.append(daysLabel);
    $('#history-help').textContent = data.history.error || (data.history.configured
      ? data.history.connected ? 'Postgres history is connected.' : 'Postgres history is configured but not connected yet.'
      : 'Set LABLOOM_PG_* environment variables on the container to store metric history in Postgres.');
    const enabled = new Set(data.unraid_banner || []);
    bannerFields.replaceChildren(...BANNER_LABELS.map(([name, label]) => {
      const box = element('label', undefined, 'check');
      const input = element('input');
      input.type = 'checkbox';
      input.name = 'unraid_banner';
      input.value = name;
      input.checked = enabled.has(name);
      box.append(input, document.createTextNode(label));
      return box;
    }));
    settingsStatus.textContent = '';
    saveSettings.disabled = false;
    if (state.updates) renderUpdatesSettings(state.updates);
    else loadUpdates().catch(() => {});
  } catch (error) {
    settingsStatus.textContent = error.message;
  }
};
$('#close-settings').onclick = () => settingsEditor.close();
$('#reset-polling').onclick = () => {
  for (const input of pollFields.querySelectorAll('input')) input.value = '';
};
$('#test-history').onclick = async () => {
  settingsStatus.textContent = 'Testing the database connection…';
  try {
    const result = await api('test-history', {});
    settingsStatus.textContent = result.error || 'Postgres history is connected.';
  } catch (error) {
    settingsStatus.textContent = error.message;
  }
};
pollForm.onsubmit = async event => {
  event.preventDefault();
  if (saveSettings.disabled) return;
  saveSettings.disabled = true;
  settingsStatus.textContent = 'Saving settings…';
  const submitted = [...new FormData(pollForm)];
  const intervals = Object.fromEntries(submitted
    .filter(([key, value]) => !['history_days', 'unraid_banner'].includes(key) && value !== '').map(([kind, value]) => [kind, Number(value)]));
  const payload = {poll_intervals: intervals, unraid_banner: submitted.filter(([key]) => key === 'unraid_banner').map(([, value]) => value)};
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

let seriesRequest = 0;
let loadingSeries = false;
async function loadSeries(force = false) {
  if (!state.historyEnabled || (loadingSeries && !force)) return;
  let targets;
  try {
    targets = state.services.filter(service => {
      if (!cloudKinds.includes(service.kind) || service.snapshot?.status !== 'online') return false;
      const visible = (state.metrics?.[service.kind] || []).some(metric =>
        ['power', 'rate'].includes(metric.id) && Object.hasOwn(service.snapshot?.metrics || {}, metric.label));
      return visible && (force || Date.now() >= (state.seriesAt[service.id] || 0));
    });
  } catch {
    return; // stale/partial state must not break the poll loop
  }
  if (!targets.length) return;
  const request = ++seriesRequest;
  loadingSeries = true;
  try {
    for (const {id} of targets) {
      try {
        // A short window keeps the card sparkline near-live: Emporia samples land
        // every polling interval, so fifteen minutes stay fresh without a big query.
        const data = await api('history?id=' + encodeURIComponent(id) + '&hours=0.25');
        if (request !== seriesRequest) return;
        if (data.error) throw new Error(data.error);
        state.series[id] = data.series || {};
        state.seriesAt[id] = Date.now() + 30_000;
      } catch {
        if (request !== seriesRequest) return;
        state.seriesAt[id] = Date.now() + 15_000;
      }
    }
    render();
  } finally {
    if (request === seriesRequest) loadingSeries = false;
  }
}

let refreshing = false;
let dashboardRequest = 0;
async function refresh(force = false) {
  // Polling continues while the tab is hidden so a backgrounded page still tracks
  // the server; visibilitychange triggers an immediate refresh on return because
  // browsers throttle hidden-tab timers.
  if (!state.session || (refreshing && !force)) return;
  const request = ++dashboardRequest;
  refreshing = true;
  try {
    await loadConfig();
    const data = await api('dashboard');
    if (!state.session || request !== dashboardRequest) return;
    const unchanged = JSON.stringify(state.services.map(({snapshot, ...service}) => [service, snapshot.status, snapshot.error, snapshot.metrics, snapshot.notes])) ===
      JSON.stringify(data.services.map(({snapshot, ...service}) => [service, snapshot.status, snapshot.error, snapshot.metrics, snapshot.notes]));
    state.services = data.services;
    state.historyEnabled = !!data.history_enabled;
    unraidRamTotal = data.unraid_ram_total > 0 ? data.unraid_ram_total : null;
    pushUnraid(data.unraid_graphs);
    const emporiaReady = data.services.some(item => item.kind in EMPORIA_LABELS);
    $('#tab-emporia').hidden = !emporiaReady;
    if (!emporiaReady && state.view === 'emporia') setView('overview');
    const ecovacsReady = data.services.some(item => item.kind === 'ecovacs');
    $('#tab-ecovacs').hidden = !ecovacsReady;
    if (!ecovacsReady && state.view === 'ecovacs') setView('overview');
    if (force || !unchanged) render();
    loadSeries(force).catch(() => {}); // series are best-effort; never break refresh
  } catch (error) {
    $('#notice').textContent = error.message;
  } finally {
    if (request === dashboardRequest) refreshing = false;
  }
}

async function loadUpdates(force = false) {
  if (!state.session) return;
  try {
    state.updates = await api(force ? 'updates/check' : 'updates', force ? {} : undefined);
    renderUpdateBanner();
    if (settingsEditor.open) renderUpdatesSettings(state.updates);
  } catch {
    /* Update checks are best-effort; never break the dashboard for PyPI. */
  }
}

function renderUpdateBanner() {
  const banner = $('#update-banner');
  const visible = state.updates?.visible || [];
  if (!state.updates?.enabled || !visible.length) {
    banner.hidden = true;
    banner.replaceChildren();
    return;
  }
  banner.hidden = false;
  banner.className = 'update-banner';
  banner.replaceChildren(
    element('span', 'Dependency updates available: ' + visible.map(item =>
      `${item.name} ${item.installed || 'not installed'} → ${item.latest}${item.status === 'out_of_range' ? ' (outside the pinned range)' : ''}`).join(' · ')),
    button('Details', () => $('#settings').click()),
    button('Dismiss', async () => {
      try {
        state.updates = await api('updates/dismiss', {dismissed: Object.fromEntries(visible.map(item => [item.name, item.latest]))});
        renderUpdateBanner();
        if (settingsEditor.open) renderUpdatesSettings(state.updates);
      } catch (error) {
        $('#notice').textContent = error.message;
      }
    }));
}

function renderUpdatesSettings(data) {
  const fields = $('#updates-fields');
  const status = $('#updates-status');
  if (!data?.enabled) {
    fields.replaceChildren(element('p', 'Dependency checks run once an EcoVacs integration is configured.'));
    status.textContent = '';
    return;
  }
  fields.replaceChildren(...(data.packages || []).map(item => {
    const row = element('div', undefined, 'update-row');
    const label = element('span', `${item.name}: ${item.installed || 'not installed'} → ${item.latest || 'unknown'}`, 'update-status-' + item.status);
    row.append(label);
    if (item.latest) {
      const link = element('a', 'PyPI', 'update-link');
      link.href = item.url;
      link.target = '_blank';
      link.rel = 'noopener noreferrer';
      row.append(link);
    }
    if (['available', 'out_of_range'].includes(item.status) && data.dismissed?.[item.name] !== item.latest) {
      row.append(button('Dismiss', async () => {
        try {
          state.updates = await api('updates/dismiss', {name: item.name, latest: item.latest});
          renderUpdateBanner();
          renderUpdatesSettings(state.updates);
        } catch (error) {
          status.textContent = error.message;
        }
      }));
    }
    return row;
  }));
  status.textContent = data.error || (data.checked_at
    ? `Last checked ${new Date(data.checked_at * 1000).toLocaleString()}.` : 'Not checked yet.');
}

$('#check-updates').onclick = async () => {
  $('#updates-status').textContent = 'Checking PyPI…';
  await loadUpdates(true);
};

async function loadVersion() {
  try {
    const data = await api('version');
    $('#version').textContent = 'v' + data.version;
  } catch {
    /* Version is a cosmetic detail; the footer brand still shows. */
  }
}

async function showSession() {
  const epoch = ++state.sessionEpoch;
  const session = await api('session');
  if (epoch !== state.sessionEpoch) return;
  state.session = session.authenticated;
  state.passwordless = session.passwordless;
  if (!state.session) {
    dashboardRequest++;
    seriesRequest++;
    emporiaRequest++;
    refreshing = loadingSeries = emporia.busy = false;
    state.services = [];
    state.series = {};
    state.seriesAt = {};
    state.manage = false;
    state.historyEnabled = false;
    state.updates = null;
    $('#update-banner').hidden = true;
    cardCache.clear();
    emporia.series = [];
    emporia.live = [];
    emporia.liveCircuits = [];
    emporia.liveFilters.clear();
    updateEmporiaLive = null;
    emporia.devices = [];
    emporia.device = '';
    emporia.drill = null;
    emporiaControlsKey = '';
    emporiaChartAnimKey = '';
    pushUnraid({});
    for (const dialog of document.querySelectorAll('dialog[open]')) dialog.close();
    for (const selector of ['#groups', '#emporia-chart', '#emporia-summary', '#emporia-circuits']) {
      $(selector).replaceChildren();
    }
  }
  if (!state.session && state.view !== 'overview') setView('overview');
  $('#auth').hidden = state.session;
  // Each view is shown only when signed in AND it is the active view; otherwise a
  // logged-out visitor saw the Emporia section under the sign-in form, and signing
  // back in from the Emporia tab showed the dashboard and Emporia views at once.
  $('#dashboard').hidden = !state.session || state.view !== 'overview';
  $('#emporia-view').hidden = !state.session || state.view !== 'emporia';
  $('#ecovacs-view').hidden = !state.session || state.view !== 'ecovacs';
  if (!state.session && ecovacsPage.timer) {
    clearInterval(ecovacsPage.timer);
    ecovacsPage.timer = null;
  }
  if (!state.session) {
    ecovacsPage.cleaning = false;
    stopEcovacsMapTimer();
  }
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
  if (state.session) {
    await refresh(true);
    loadUpdates().catch(() => {});
  }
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
// ---- View tabs ----
function setView(view) {
  state.view = view;
  $('#dashboard').hidden = view !== 'overview' || !state.session;
  $('#emporia-view').hidden = view !== 'emporia' || !state.session;
  $('#ecovacs-view').hidden = view !== 'ecovacs' || !state.session;
  $('#tab-overview').classList.toggle('active', view === 'overview');
  $('#tab-emporia').classList.toggle('active', view === 'emporia');
  $('#tab-ecovacs').classList.toggle('active', view === 'ecovacs');
  if (ecovacsPage.timer) {
    clearInterval(ecovacsPage.timer);
    ecovacsPage.timer = null;
  }
  ecovacsPage.cleaning = false;
  stopEcovacsMapTimer();
  render();
  if (view === 'emporia') loadEmporia();
  if (view === 'ecovacs') {
    // Page first: its status refresh populates the room list the map labels use.
    loadEcovacsPage().then(() => loadEcovacsMap());
    ecovacsPage.timer = setInterval(() => {
      if (state.view === 'ecovacs' && state.session) loadEcovacsPage();
    }, 20000);
  }
}
$('#tab-overview').onclick = () => setView('overview');
$('#tab-emporia').onclick = () => setView('emporia');
$('#tab-ecovacs').onclick = () => setView('ecovacs');

// ---- Unraid banner: live 60-second graphs kept in the browser ----
const unraidBuffers = {};
let unraidRamTotal = null;
function pushUnraid(graphs) {
  graphs = graphs || {};
  const now = Date.now();
  for (const [name, value] of Object.entries(graphs)) {
    if (!Number.isFinite(value)) continue;
    const buffer = unraidBuffers[name] || (unraidBuffers[name] = []);
    buffer.push([now, value]);
  }
  // Age out by receipt time only: a metric missing from one poll keeps its
  // recent samples until they fall outside the 60-second window.
  for (const buffer of Object.values(unraidBuffers)) {
    while (buffer.length && now - buffer[0][0] > 60_000) buffer.shift();
  }
  renderBanner();
}

// Banner graph SVG structures persist between polls: each two-second tick only
// rewrites the polyline points and readout text instead of rebuilding nodes.
const BANNER_GEO = {width: 260, height: 56, left: 52, right: 6, top: 6, bottom: 16};
const bannerCells = {};
let bannerOrder = '';

function createBannerCell(name, label, unit) {
  const {width, height, left, top} = BANNER_GEO;
  const plotW = width - left - BANNER_GEO.right, plotH = height - top - BANNER_GEO.bottom;
  const ns = 'http://www.w3.org/2000/svg';
  const svg = document.createElementNS(ns, 'svg');
  svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
  svg.setAttribute('class', 'banner-graph');
  const labels = [];
  for (const fraction of [0, 0.5, 1]) {
    const y = top + plotH - fraction * plotH;
    const grid = document.createElementNS(ns, 'line');
    grid.setAttribute('x1', left); grid.setAttribute('x2', width - BANNER_GEO.right);
    grid.setAttribute('y1', y); grid.setAttribute('y2', y);
    grid.setAttribute('class', 'emporia-grid');
    const text = document.createElementNS(ns, 'text');
    text.setAttribute('x', left - 4); text.setAttribute('y', y + 4);
    text.setAttribute('text-anchor', 'end');
    text.setAttribute('class', 'emporia-axis');
    labels.push(text);
    svg.append(grid, text);
  }
  const polyline = document.createElementNS(ns, 'polyline');
  svg.append(polyline);
  for (const [text, seconds] of [['-60s', 60], ['-30s', 30], ['now', 0]]) {
    const node = document.createElementNS(ns, 'text');
    node.setAttribute('x', left + (1 - seconds / 60) * plotW);
    node.setAttribute('y', height - 4);
    node.setAttribute('text-anchor', seconds === 60 ? 'start' : seconds === 0 ? 'end' : 'middle');
    node.setAttribute('class', 'emporia-axis');
    node.textContent = text;
    svg.append(node);
  }
  const value = element('span', '', 'banner-value');
  const cell = element('div', undefined, 'banner-cell');
  // Title first, then the graph, then the value below both.
  cell.append(element('span', label, 'banner-label'), svg, value);
  return {name, unit, cell, polyline, labels, value, scale: null};
}

function updateBannerCell(entry, now = Date.now(), animate = false) {
  const points = (unraidBuffers[entry.name] || []).filter(([stamp, value]) =>
    Number.isFinite(stamp) && Number.isFinite(value) && now - stamp <= 60_000);
  if (!points.length) return;
  const {left, top} = BANNER_GEO;
  const plotW = BANNER_GEO.width - left - BANNER_GEO.right, plotH = BANNER_GEO.height - top - BANNER_GEO.bottom;
  // Percent graphs keep a fixed 0–100 scale; GiB graphs scale to the host total when the
  // server reports it, or to the largest sample otherwise.
  let scale = entry.unit === 'GiB' && unraidRamTotal > 0 ? unraidRamTotal : entry.unit === 'GiB' ? 0 : 100;
  if (!scale) for (const [, value] of points) scale = Math.max(scale, value);
  if (!(scale > 0)) scale = 100;
  if (entry.scale !== scale) {
    entry.scale = scale;
    const fmt = value => scale >= 16 ? Math.round(value) : value.toFixed(1);
    // The unit rides on the top gridline so the axis states what it measures.
    entry.labels[0].textContent = fmt(0);
    entry.labels[1].textContent = fmt(scale * 0.5);
    entry.labels[2].textContent = entry.unit === '%' ? `${fmt(scale)}%` : `${fmt(scale)} ${entry.unit}`;
  }
  if (points.length > 1) {
    // The window is anchored to wall-clock time, not the last sample, so the
    // graph scrolls continuously between polls. Between polls the leading
    // edge is a linear extrapolation from the last two samples, capped at
    // one sample interval, so the line keeps moving instead of draining.
    const plotted = [...points];
    const [prevStamp, prevValue] = points.at(-2);
    const [lastStamp, lastValue] = points.at(-1);
    if (now > lastStamp && lastStamp > prevStamp) {
      const fraction = Math.min(1, (now - lastStamp) / (lastStamp - prevStamp));
      plotted.push([lastStamp + fraction * (lastStamp - prevStamp), lastValue + fraction * (lastValue - prevValue)]);
    }
    const coords = plotted.map(([stamp, value]) =>
      `${(left + plotW - ((now - stamp) / 60_000) * plotW).toFixed(1)},${(top + plotH - (Math.min(scale, Math.max(0, value)) / scale) * plotH).toFixed(1)}`);
    entry.polyline.setAttribute('points', coords.join(' '));
  }
  if (!animate) {
    const last = points[points.length - 1];
    entry.value.textContent = entry.unit === '%' ? last[1].toFixed(1) + '%' : `${last[1].toFixed(1)} ${entry.unit}`;
  }
}

// One frame loop for the whole banner; it repaints every visible cell from
// the buffers, so polls only add data and the loop only moves time forward.
let bannerRaf = null;
function startBannerAnimation() {
  if (bannerRaf !== null || reducedMotion() || !hasAnimationFrame()) return;
  const tick = () => {
    bannerRaf = requestAnimationFrame(tick);
    if (document.hidden) return;
    for (const [name] of BANNER_LABELS) {
      const entry = bannerCells[name];
      if (entry && (unraidBuffers[name] || []).length > 1) updateBannerCell(entry, Date.now(), true);
    }
  };
  bannerRaf = requestAnimationFrame(tick);
}
function stopBannerAnimation() {
  if (bannerRaf !== null && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(bannerRaf);
  bannerRaf = null;
}

// With every graph enabled the banner wraps onto several rows; the page's bottom padding
// follows its real height so cards and the footer are never hidden behind it.
if (typeof ResizeObserver !== 'undefined') {
  const bannerHost = $('#unraid-banner');
  new ResizeObserver(() => document.body.style.setProperty('--banner-h', `${bannerHost.offsetHeight}px`)).observe(bannerHost);
}

function renderBanner() {
  const host = $('#unraid-banner');
  const cells = BANNER_LABELS.filter(([name]) => (unraidBuffers[name] || []).length > 1);
  host.hidden = !cells.length;
  document.body.classList.toggle('banner-visible', !!cells.length);
  const order = cells.map(([name]) => name).join(',');
  if (order !== bannerOrder) {
    bannerOrder = order;
    for (const [name, label, unit] of cells) {
      if (!bannerCells[name]) bannerCells[name] = createBannerCell(name, label, unit);
    }
    host.replaceChildren(...cells.map(([name]) => bannerCells[name].cell));
  }
  for (const [name] of cells) updateBannerCell(bannerCells[name]);
  if (cells.length) startBannerAnimation();
  else stopBannerAnimation();
}

// ---- Emporia history viewer: charts the Postgres sample history, not the Emporia cloud ----
// The Live preset replays recent power samples as a near-live watt graph; the other
// presets bucket the same samples into kWh energy bars.
const EMPORIA_LIVE_MINUTES = 30;
const emporia = {
  kind: '', preset: 'live', drill: null, devices: [], device: '', series: [], live: [],
  liveCircuits: [], liveFilters: new Map(), error: '', busy: false
};

const emporiaWatts = value => Math.abs(value) >= 1000 ? `${(value / 1000).toFixed(2)} kW` : `${Math.round(value)} W`;

// The whole-home series has its own color. Keep circuit colors tied to their
// hardware IDs while the rolling window gains or loses samples.
const EMPORIA_CIRCUIT_COLORS = ['#58ddbf', '#ffc66e', '#64baff', '#ff88b5', '#c7a2ff', '#b8df6e',
  '#ff9c7a', '#5adce9', '#e6da72', '#d495db', '#63a4ed', '#f3b3df', '#55c27d', '#ffa0a3', '#b6c2d6', '#da9c58'];
const EMPORIA_WATT_FORMAT = new Intl.NumberFormat(undefined, {maximumFractionDigits: 1});
const EMPORIA_SAMPLE_TIME = new Intl.DateTimeFormat(undefined, {hour: 'numeric', minute: '2-digit', second: '2-digit'});

// Only the Vue Live view remembers which circuits are hidden, and only in this
// browser. Keyed by device so each monitor restores its own selection.
const EMPORIA_VUE_HIDDEN_KEY = 'labloom:emporia-vue-hidden-circuits';
function loadEmporiaVueHidden(device) {
  try {
    if (typeof localStorage === 'undefined') return new Set();
    const saved = JSON.parse(localStorage.getItem(EMPORIA_VUE_HIDDEN_KEY) || '{}');
    const ids = saved && typeof saved === 'object' && !Array.isArray(saved) ? saved[String(device || '')] : undefined;
    return new Set(Array.isArray(ids) ? ids.filter(id => typeof id === 'string') : []);
  } catch { /* storage unavailable or corrupt: start with everything shown */ return new Set(); }
}
function saveEmporiaVueHidden(device, hidden) {
  if (emporia.kind !== 'emporia_vue') return;
  try {
    if (typeof localStorage === 'undefined') return;
    let saved = JSON.parse(localStorage.getItem(EMPORIA_VUE_HIDDEN_KEY) || '{}');
    if (!saved || typeof saved !== 'object' || Array.isArray(saved)) saved = {};
    const key = String(device || '');
    if (hidden.size) saved[key] = [...hidden];
    else delete saved[key];
    localStorage.setItem(EMPORIA_VUE_HIDDEN_KEY, JSON.stringify(saved));
  } catch { /* storage unavailable: the in-memory set still survives re-renders */ }
}

function emporiaLiveSeries() {
  const deviceKey = JSON.stringify([emporia.kind, emporia.device]);
  if (!emporia.liveFilters.has(deviceKey)) {
    emporia.liveFilters.set(deviceKey, {colors: new Map(),
      hidden: emporia.kind === 'emporia_vue' ? loadEmporiaVueHidden(emporia.device) : new Set()});
  }
  const filters = emporia.liveFilters.get(deviceKey);
  const circuits = [...emporia.liveCircuits].sort((a, b) => byName.compare(a.id, b.id));
  const series = circuits.map(circuit => {
    if (!filters.colors.has(circuit.id)) {
      const index = filters.colors.size;
      filters.colors.set(circuit.id, EMPORIA_CIRCUIT_COLORS[index] || `hsl(${index * 137.508 % 360} 75% 69%)`);
    }
    return {...circuit, color: filters.colors.get(circuit.id)};
  });
  if (emporia.live.length) {
    const name = emporia.kind === 'emporia_vue' ? 'Whole home' : 'Charging';
    series.unshift({id: 'power', name, color: '#b1bbff', points: emporia.live});
  }
  saveEmporiaVueHidden(emporia.device, filters.hidden);
  return {series, hidden: filters.hidden};
}

function emporiaLiveSvg(tag, attributes) {
  const node = document.createElementNS('http://www.w3.org/2000/svg', tag);
  for (const [key, value] of Object.entries(attributes)) node.setAttribute(key, value);
  return node;
}

function emporiaLiveScale(series) {
  let low = 0, high = 1;
  for (const readings of series) {
    for (const point of readings.points) {
      low = Math.min(low, point.w);
      high = Math.max(high, point.w);
    }
  }
  const rawStep = (high - low) / 4;
  const power = 10 ** Math.floor(Math.log10(rawStep));
  const step = [1, 2, 2.5, 5, 10].map(value => value * power).find(value => value >= rawStep);
  return [Math.floor(low / step) * step, Math.ceil(high / step) * step, step];
}

function emporiaLiveView(chart) {
  const panel = element('div', undefined, 'emporia-live');
  const heading = element('div', undefined, 'emporia-live-heading');
  const count = element('span', undefined, 'field-help');
  heading.append(element('h2', 'Power draw'), count);

  const filters = element('div', undefined, 'emporia-live-filters');
  const legend = element('div', undefined, 'emporia-live-legend');
  legend.setAttribute('role', 'group');
  legend.setAttribute('aria-label', 'Visible power readings');
  const actions = element('div', undefined, 'emporia-live-actions');
  const showAll = button('All circuits', () => setCircuits(true));
  const clear = button('Clear circuits', () => setCircuits(false));
  actions.append(showAll, clear);
  filters.append(legend, actions);

  const status = element('p', undefined, 'emporia-live-empty field-help');
  const graph = element('div', undefined, 'emporia-live-graph');
  const unit = element('div', 'Watts', 'emporia-live-unit');
  const plot = element('div', undefined, 'emporia-live-plot');
  plot.tabIndex = 0;
  plot.setAttribute('role', 'group');
  plot.setAttribute('aria-label', 'Live power readings. Use the arrow keys to inspect samples.');
  const svg = emporiaLiveSvg('svg', {viewBox: '0 0 100 100', preserveAspectRatio: 'none', 'aria-hidden': 'true'});
  const yTicks = element('div', undefined, 'emporia-live-y-ticks');
  const xTicks = element('div', undefined, 'emporia-live-x-ticks');
  xTicks.setAttribute('aria-hidden', 'true');
  yTicks.setAttribute('aria-hidden', 'true');
  for (let minutes = 30; minutes >= 0; minutes -= 5) {
    xTicks.append(element('span', minutes ? `−${minutes}m` : 'Now'));
  }

  const cursor = element('div', undefined, 'emporia-live-cursor');
  cursor.hidden = true;
  cursor.setAttribute('aria-hidden', 'true');
  const tooltip = element('div', undefined, 'emporia-live-tooltip');
  tooltip.hidden = true;
  plot.append(svg, yTicks, cursor, tooltip);
  graph.append(unit, plot, xTicks);
  panel.append(heading, filters, status, graph);
  chart.replaceChildren(panel);

  let series = [], circuits = [], visible = [], stamps = [], hidden = new Set();
  let xAt, yAt, lastLegend, activeStamp, pointerX;
  let keyboard = false;
  // Live animation state: paths persist between frames and only their `d`
  // is rewritten as wall-clock time scrolls the window; the y-scale and
  // grid are rebuilt only when a new poll changes them.
  let liveScale = null, liveGap = Infinity, lastScaleKey = '', liveRaf = null;
  const lineNodes = new Map();

  function setCircuits(show) {
    for (const {id} of circuits) {
      if (show) hidden.delete(id);
      else hidden.add(id);
    }
    draw();
  }

  function showSample(stamp) {
    activeStamp = stamp;
    cursor.hidden = tooltip.hidden = stamp === undefined;
    if (stamp === undefined) return;

    const x = xAt(stamp);
    cursor.style.left = `${x}%`;
    cursor.replaceChildren();
    const time = new Date(stamp * 1000);
    const title = element('time', EMPORIA_SAMPLE_TIME.format(time));
    title.dateTime = time.toISOString();
    const readings = element('div', undefined, 'emporia-live-readings');
    for (const {name, color, readingsAt} of visible) {
      const watts = readingsAt.get(stamp);
      const row = element('div', undefined, 'emporia-live-reading');
      const swatch = element('span', undefined, 'emporia-live-swatch');
      swatch.style.setProperty('--circuit-color', color);
      row.append(swatch, element('span', name),
        element('strong', watts === undefined ? 'No reading' : `${EMPORIA_WATT_FORMAT.format(watts)} W`));
      readings.append(row);
      if (watts === undefined) continue;
      const marker = element('span', undefined, 'emporia-live-marker');
      marker.style.backgroundColor = color;
      marker.style.top = `${yAt(watts)}%`;
      cursor.append(marker);
    }
    tooltip.replaceChildren(title, readings);
    const distance = x * plot.clientWidth / 100;
    const maxLeft = plot.clientWidth - tooltip.offsetWidth - 4;
    const left = distance + 12 <= maxLeft ? distance + 12 : distance - tooltip.offsetWidth - 12;
    tooltip.style.left = `${Math.max(4, Math.min(maxLeft, left))}px`;
  }

  function closestStamp(fraction) {
    if (!stamps.length) return undefined;
    return stamps.reduce((nearest, stamp) =>
      Math.abs(xAt(stamp) - fraction) < Math.abs(xAt(nearest) - fraction) ? stamp : nearest, stamps[0]);
  }

  function pointAt(event) {
    keyboard = false;
    tooltip.removeAttribute('aria-live');
    const bounds = plot.getBoundingClientRect();
    pointerX = Math.max(0, Math.min(100, (event.clientX - bounds.left) / bounds.width * 100));
    const stamp = closestStamp(pointerX);
    if (stamp !== activeStamp || tooltip.hidden) showSample(stamp);
  }

  plot.onpointerdown = plot.onpointermove = pointAt;
  plot.onpointerleave = event => {
    if (event.pointerType === 'touch') return;
    pointerX = undefined;
    if (!keyboard) showSample(undefined);
  };
  plot.onfocus = () => {
    keyboard = true;
    tooltip.setAttribute('aria-live', 'polite');
    showSample(activeStamp ?? stamps.at(-1));
  };
  plot.onblur = () => {
    keyboard = false;
    tooltip.removeAttribute('aria-live');
    if (pointerX === undefined) showSample(undefined);
  };
  plot.onkeydown = event => {
    if (event.key === 'Escape') {
      showSample(undefined);
      return;
    }
    if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
    event.preventDefault();
    keyboard = true;
    tooltip.setAttribute('aria-live', 'polite');
    const index = stamps.indexOf(activeStamp);
    if (event.key === 'Home') showSample(stamps[0]);
    else if (event.key === 'End' || index < 0) showSample(stamps.at(-1));
    else showSample(stamps[Math.max(0, Math.min(stamps.length - 1, index + (event.key === 'ArrowLeft' ? -1 : 1)))]);
  };

  function paintLive() {
    if (!liveScale || !stamps.length) return;
    const [min, max, step] = liveScale;
    const now = Date.now() / 1000;
    const start = now - EMPORIA_LIVE_MINUTES * 60;
    xAt = stamp => Math.max(0, Math.min(100, (stamp - start) / (now - start) * 100));
    yAt = watts => (max - watts) / (max - min) * 100;
    const scaleKey = `${min},${max},${step}`;
    if (scaleKey !== lastScaleKey) {
      lastScaleKey = scaleKey;
      lineNodes.clear();
      svg.replaceChildren();
      yTicks.replaceChildren();
      for (let i = 0; i <= Math.round((max - min) / step); i++) {
        const watts = min + step * i;
        const y = yAt(watts);
        const tick = element('span', EMPORIA_WATT_FORMAT.format(watts));
        tick.style.top = `${y}%`;
        yTicks.append(tick);
        svg.append(emporiaLiveSvg('line', {x1: 0, x2: 100, y1: y, y2: y, class: 'emporia-grid'}));
      }
      for (const x of [0, 100 / 6, 200 / 6, 50, 400 / 6, 500 / 6, 100]) {
        svg.append(emporiaLiveSvg('line', {x1: x, x2: x, y1: 0, y2: 100, class: 'emporia-live-grid'}));
      }
    }
    const seen = new Set();
    for (const {id, color, readingsAt} of visible) {
      seen.add(id);
      let node = lineNodes.get(id);
      if (!node) {
        node = emporiaLiveSvg('path', {stroke: color, class: 'emporia-live-line'});
        lineNodes.set(id, node);
      }
      let path = '';
      let previous = null;
      for (const stamp of stamps) {
        const watts = readingsAt.get(stamp);
        if (watts === undefined) {
          previous = null;
          continue;
        }
        const xy = `${xAt(stamp).toFixed(3)} ${yAt(watts).toFixed(3)}`;
        path += previous === null || stamp - previous > liveGap ? `M${xy}h0` : `L${xy}`;
        previous = stamp;
      }
      node.setAttribute('d', path);
      svg.append(node);
    }
    for (const [id, node] of lineNodes) if (!seen.has(id)) { node.remove(); lineNodes.delete(id); }
    // The cursor follows the scrolling window; only rebuild the tooltip when
    // the inspected sample actually changes.
    if (pointerX !== undefined) {
      const stamp = closestStamp(pointerX);
      if (stamp !== activeStamp || cursor.hidden) showSample(stamp);
      else cursor.style.left = `${xAt(stamp)}%`;
    } else if (keyboard && activeStamp !== undefined) {
      if (stamps.includes(activeStamp)) cursor.style.left = `${xAt(activeStamp)}%`;
      else showSample(stamps[0]);
    } else if (!cursor.hidden) showSample(undefined);
  }

  function startLiveAnimation() {
    if (liveRaf !== null || reducedMotion() || !hasAnimationFrame()) return;
    const tick = () => {
      liveRaf = requestAnimationFrame(tick);
      if (panel.isConnected === false || document.hidden || state.view !== 'emporia') return;
      paintLive();
    };
    liveRaf = requestAnimationFrame(tick);
  }
  function stopLiveAnimation() {
    if (liveRaf !== null && typeof cancelAnimationFrame === 'function') cancelAnimationFrame(liveRaf);
    liveRaf = null;
  }

  function draw() {
    // Legend toggles and All/Clear mutate `hidden` directly, so persist here
    // as well as in emporiaLiveSeries().
    saveEmporiaVueHidden(emporia.device, hidden);
    const legendKey = JSON.stringify(series.map(({id, name, color}) => [id, name, color]));
    if (lastLegend !== legendKey) {
      lastLegend = legendKey;
      legend.replaceChildren(...series.map(({id, name}) => button(name, () => {
        if (hidden.has(id)) hidden.delete(id);
        else hidden.add(id);
        draw();
      })));
    }
    series.forEach(({id}, index) => {
      const toggle = legend.children[index];
      const shown = !hidden.has(id);
      toggle.classList.toggle('selected', shown);
      toggle.setAttribute('aria-pressed', String(shown));
    });
    const shown = circuits.filter(({id}) => !hidden.has(id)).length;
    count.textContent = `${shown} of ${circuits.length} circuits shown`;
    count.hidden = filters.hidden = circuits.length === 0;
    showAll.disabled = shown === circuits.length;
    clear.disabled = shown === 0;

    visible = series.filter(({id}) => !hidden.has(id)).map(item =>
      ({...item, readingsAt: new Map(item.points.map(({t, w}) => [t, w]))}));
    graph.hidden = visible.length === 0;
    status.hidden = !graph.hidden;
    status.textContent = 'Select a circuit or Whole home to show power readings.';
    if (graph.hidden) {
      stopLiveAnimation();
      lineNodes.clear();
      lastScaleKey = '';
      svg.replaceChildren();
      showSample(undefined);
      return;
    }

    stamps = [...new Set(series.flatMap(item => item.points.map(point => point.t)))].sort((a, b) => a - b);
    if (!stamps.length) {
      stopLiveAnimation();
      showSample(undefined);
      return;
    }
    const intervals = stamps.slice(1).map((stamp, index) => stamp - stamps[index]).sort((a, b) => a - b);
    liveGap = intervals.length < 2 ? Infinity : 2.5 * intervals[Math.floor((intervals.length - 1) / 2)];
    liveScale = emporiaLiveScale(visible);
    paintLive();
    startLiveAnimation();
  }

  return (readings, toggledOff) => {
    series = readings;
    circuits = series.filter(({id}) => id !== 'power');
    hidden = toggledOff;
    draw();
  };
}

let updateEmporiaLive;

function emporiaRanges() {
  const now = new Date();
  const midnight = new Date(now.getFullYear(), now.getMonth(), now.getDate());
  const week = new Date(midnight);
  week.setDate(midnight.getDate() - midnight.getDay());
  return {
    today: ['HOURS', midnight.getTime()],
    week: ['DAYS', week.getTime()],
    month: ['DAYS', new Date(now.getFullYear(), now.getMonth(), 1).getTime()],
    year: ['MONTHS', new Date(now.getFullYear(), 0, 1).getTime()],
  };
}

function emporiaWindow() {
  // A drill is an object, a preset is an [resolution, start] pair; never destructure
  // the object directly or array destructuring throws "is not iterable".
  const drill = emporia.drill;
  const [resolution, start] = drill ? [drill.resolution, drill.start] : emporiaRanges()[emporia.preset];
  return {resolution, start, end: Math.min(drill?.end ?? Infinity, Date.now())};
}

// The Emporia cloud documents window parameters as YYYY-MM-DDTHH:MM:SSZ; match that
// shape exactly instead of toISOString()'s millisecond form.
const emporiaStamp = ms => new Date(ms).toISOString().replace(/\.\d{3}Z$/, 'Z');

// Usage points normally carry ISO timestamps; accept epoch seconds/milliseconds too so an
// API shape change cannot silently empty the chart.
function emporiaPointStamp(value) {
  if (typeof value === 'string' && /^\d+$/.test(value.trim())) value = Number(value);
  if (typeof value === 'number' && Number.isFinite(value)) return value >= 1e12 ? value : value * 1000;
  return Date.parse(value);
}

let emporiaRequest = 0;
async function loadEmporia() {
  const kinds = [...new Set(state.services.map(item => item.kind).filter(kind => kind in EMPORIA_LABELS))];
  if (!kinds.length || !state.session) return;
  if (!kinds.includes(emporia.kind)) {
    emporia.kind = kinds[0];
    emporia.device = '';
  }
  const request = ++emporiaRequest;
  emporia.busy = true;
  const liveView = emporia.preset === 'live' && !emporia.drill;
  try {
    const params = new URLSearchParams({kind: emporia.kind});
    if (liveView) {
      params.set('minutes', EMPORIA_LIVE_MINUTES);
    } else {
      const {resolution, start, end} = emporiaWindow();
      params.set('resolution', resolution);
      params.set('start', emporiaStamp(start));
      params.set('end', emporiaStamp(end));
      params.set('tz', Intl.DateTimeFormat().resolvedOptions().timeZone);
    }
    if (emporia.device) params.set('device_id', emporia.device);
    const data = await api((liveView ? 'emporia/live?' : 'emporia/history?') + params.toString());
    if (request !== emporiaRequest) return;
    if (data.error) throw new Error(data.error);
    emporia.error = '';
    emporia.devices = data.devices || [];
    emporia.device = data.device_id || '';
    emporia.live = liveView ? (data.points || []) : [];
    emporia.liveCircuits = liveView ? (data.circuits || []) : [];
    emporia.series = liveView ? [] : (data.series || []);
  } catch (error) {
    if (request !== emporiaRequest) return;
    emporia.error = error.message;
    emporia.series = [];
    emporia.live = [];
    emporia.liveCircuits = [];
  } finally {
    if (request === emporiaRequest) emporia.busy = false;
  }
  renderEmporia();
}

function emporiaBuckets() {
  const buckets = new Map();
  for (const series of emporia.series) {
    for (const point of series.points || []) {
      const stamp = emporiaPointStamp(point.start);
      if (!Number.isFinite(stamp)) continue;
      const bucket = buckets.get(stamp) || {stamp, total: 0, parts: new Map()};
      const kwh = typeof point.kwh === 'number' ? point.kwh : 0;
      const name = series.name || 'Energy';
      bucket.parts.set(name, (bucket.parts.get(name) || 0) + kwh);
      bucket.total += kwh;
      buckets.set(stamp, bucket);
    }
  }
  return [...buckets.values()].sort((a, b) => a.stamp - b.stamp);
}

function emporiaCircuitTotals() {
  const totals = new Map();
  for (const series of emporia.series) {
    const name = series.name || 'Energy';
    totals.set(name, (totals.get(name) || 0) + (series.points || [])
      .reduce((sum, point) => sum + (typeof point.kwh === 'number' ? point.kwh : 0), 0));
  }
  return [...totals.entries()].sort((a, b) => b[1] - a[1]);
}

function emporiaDrill(stamp) {
  const date = new Date(stamp);
  const resolution = emporiaWindow().resolution;
  const year = date.getFullYear(), month = date.getMonth(), day = date.getDate();
  if (resolution === 'DAYS') {
    emporia.drill = {resolution: 'HOURS', start: new Date(year, month, day).getTime(),
      end: new Date(year, month, day + 1).getTime()};
  } else if (resolution === 'MONTHS') {
    emporia.drill = {resolution: 'DAYS', start: new Date(year, month, 1).getTime(),
      end: new Date(year, month + 1, 1).getTime()};
  } else return;
  loadEmporia();
}

function emporiaBarLabel(stamp, resolution) {
  const date = new Date(stamp);
  if (resolution === 'HOURS') {
    const hour = date.getHours();
    return hour % 12 === 0 ? (hour === 0 ? '12a' : '12p') : `${hour % 12}${hour < 12 ? 'a' : 'p'}`;
  }
  return date.toLocaleDateString(undefined, resolution === 'MONTHS' ? {month: 'short'} : {month: 'short', day: 'numeric'});
}

function emporiaChart(buckets, resolution, animate = false) {
  const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
  svg.setAttribute('viewBox', '0 0 960 300');
  svg.setAttribute('class', animate ? 'emporia-svg enter' : 'emporia-svg');
  svg.setAttribute('role', 'img');
  const order = emporiaCircuitTotals();
  const names = order.slice(0, 12).map(([name]) => name);
  const colors = new Map(names.map((name, index) => [name, PALETTE[index % PALETTE.length]]));
  colors.set('Other', '#5a6178');
  const max = Math.max(...buckets.map(bucket => bucket.total), 0.001);
  const left = 58, right = 8, top = 16, bottom = 46;
  const plotW = 960 - left - right, plotH = 300 - top - bottom;
  const ns = 'http://www.w3.org/2000/svg';
  const yTitle = document.createElementNS(ns, 'text');
  yTitle.setAttribute('x', 14); yTitle.setAttribute('y', top + plotH / 2);
  yTitle.setAttribute('text-anchor', 'middle');
  yTitle.setAttribute('transform', `rotate(-90 14 ${top + plotH / 2})`);
  yTitle.setAttribute('class', 'emporia-axis');
  yTitle.textContent = 'kWh';
  const xTitle = document.createElementNS(ns, 'text');
  xTitle.setAttribute('x', left + plotW / 2); xTitle.setAttribute('y', 300 - 6);
  xTitle.setAttribute('text-anchor', 'middle');
  xTitle.setAttribute('class', 'emporia-axis');
  xTitle.textContent = 'Time';
  svg.append(yTitle, xTitle);
  for (const fraction of [0, 0.5, 1]) {
    const y = top + plotH - fraction * plotH;
    const grid = document.createElementNS(ns, 'line');
    grid.setAttribute('x1', left); grid.setAttribute('x2', 960 - right);
    grid.setAttribute('y1', y); grid.setAttribute('y2', y);
    grid.setAttribute('class', 'emporia-grid');
    const label = document.createElementNS(ns, 'text');
    label.setAttribute('x', left - 6); label.setAttribute('y', y + 4);
    label.setAttribute('text-anchor', 'end');
    label.setAttribute('class', 'emporia-axis');
    const value = max * fraction;
    label.textContent = value >= 100 ? Math.round(value) : value.toFixed(1);
    svg.append(grid, label);
  }
  const step = plotW / buckets.length;
  const barW = Math.min(step * 0.72, 46);
  const labelEvery = Math.ceil(buckets.length / 12);
  buckets.forEach((bucket, index) => {
    const x = left + index * step + (step - barW) / 2;
    let y = top + plotH;
    let other = 0;
    const stack = [];
    for (const [name, kwh] of bucket.parts) {
      if (colors.has(name) && name !== 'Other') stack.push([name, kwh]);
      else other += kwh;
    }
    stack.sort((a, b) => b[1] - a[1]);
    if (other > 0) stack.push(['Other', other]);
    for (const [name, kwh] of stack) {
      const height = (kwh / max) * plotH;
      const rect = document.createElementNS(ns, 'rect');
      rect.setAttribute('x', x); rect.setAttribute('width', barW);
      rect.setAttribute('y', y - height); rect.setAttribute('height', Math.max(height, 0.5));
      rect.setAttribute('fill', colors.get(name) || '#5a6178');
      if (animate) rect.style.animationDelay = `${Math.min(index * 18, 450)}ms`;
      svg.append(rect);
      y -= height;
    }
    const hit = document.createElementNS(ns, 'rect');
    hit.setAttribute('x', left + index * step); hit.setAttribute('width', step);
    hit.setAttribute('y', top); hit.setAttribute('height', plotH);
    hit.setAttribute('class', 'emporia-hit');
    const title = document.createElementNS(ns, 'title');
    const lines = [`${emporiaBarLabel(bucket.stamp, resolution)} · ${bucket.total.toFixed(2)} kWh`];
    for (const [name, kwh] of [...bucket.parts].sort((a, b) => b[1] - a[1])) lines.push(`${name}: ${kwh.toFixed(2)} kWh`);
    title.textContent = lines.join('\n');
    hit.append(title);
    if (resolution === 'DAYS' || resolution === 'MONTHS') {
      hit.setAttribute('class', 'emporia-hit drill');
      hit.addEventListener('click', () => emporiaDrill(bucket.stamp));
    }
    svg.append(hit);
    if (index % labelEvery === 0) {
      const label = document.createElementNS(ns, 'text');
      label.setAttribute('x', left + index * step + step / 2); label.setAttribute('y', top + plotH + 18);
      label.setAttribute('text-anchor', 'middle');
      label.setAttribute('class', 'emporia-axis');
      label.textContent = emporiaBarLabel(bucket.stamp, resolution);
      svg.append(label);
    }
  });
  return svg;
}

let emporiaControlsKey = '';
// History bars grow only when the view itself changes (kind, device, preset,
// or drill), never on a 30-second refresh of the same window.
let emporiaChartAnimKey = '';
function renderEmporia() {
  const kinds = [...new Set(state.services.map(item => item.kind).filter(kind => kind in EMPORIA_LABELS))];
  if (!kinds.length) return;
  if (!kinds.includes(emporia.kind)) emporia.kind = kinds[0];
  // Rebuild selects/range buttons only when their inputs actually change,
  // not on every 30-second poll.
  const controlsKey = JSON.stringify([kinds, emporia.devices.map(device => [device.device_id, device.name || '']),
    emporia.kind, emporia.device, emporia.preset, !!emporia.drill]);
  if (controlsKey !== emporiaControlsKey) {
    emporiaControlsKey = controlsKey;
    const kindField = $('#emporia-kind-field');
    kindField.hidden = kinds.length < 2;
    const kindSelect = $('#emporia-kind');
    kindSelect.replaceChildren(...kinds.map(kind => {
      const option = element('option', EMPORIA_LABELS[kind]);
      option.value = kind;
      return option;
    }));
    kindSelect.value = emporia.kind;
    const deviceField = $('#emporia-device-field');
    deviceField.hidden = emporia.devices.length < 2;
    const deviceSelect = $('#emporia-device');
    deviceSelect.replaceChildren(...emporia.devices.map(device => {
      const option = element('option', device.name || device.device_id);
      option.value = device.device_id;
      return option;
    }));
    if (emporia.device) deviceSelect.value = emporia.device;
    const ranges = $('#emporia-range');
    ranges.replaceChildren(...[['live', 'Live'], ['today', 'Today'], ['week', 'Week'], ['month', 'Month'], ['year', 'Year']].map(([id, label]) => {
      const node = button(label, () => {
        emporia.preset = id;
        emporia.drill = null;
        loadEmporia();
      });
      node.classList.toggle('active', !emporia.drill && emporia.preset === id);
      return node;
    }));
  }
  const summary = $('#emporia-summary');
  summary.replaceChildren();
  const chart = $('#emporia-chart');
  const circuits = $('#emporia-circuits');
  circuits.replaceChildren();
  if (emporia.error) {
    updateEmporiaLive = null;
    summary.textContent = emporia.error;
    chart.replaceChildren();
    return;
  }
  if (emporia.preset === 'live' && !emporia.drill) {
    const empty = emporia.busy ? 'Loading…' : `No power samples in the last ${EMPORIA_LIVE_MINUTES} minutes.`;
    if (emporia.live.length) {
      const last = emporia.live[emporia.live.length - 1].w;
      const average = emporia.live.reduce((sum, point) => sum + point.w, 0) / emporia.live.length;
      summary.textContent = `${emporiaWatts(last)} now · ${emporiaWatts(average)} average · last ${EMPORIA_LIVE_MINUTES}m`;
    }
    if (emporia.live.length || emporia.liveCircuits.length) {
      updateEmporiaLive ??= emporiaLiveView(chart);
      const {series, hidden} = emporiaLiveSeries();
      updateEmporiaLive(series, hidden);
    } else {
      updateEmporiaLive = null;
      chart.replaceChildren(element('p', empty, 'field-help'));
    }
    return;
  }
  updateEmporiaLive = null;
  const buckets = emporiaBuckets();
  const totals = emporiaCircuitTotals();
  const total = totals.reduce((sum, [, kwh]) => sum + kwh, 0);
  const {resolution} = emporiaWindow();
  const chartAnimKey = JSON.stringify([emporia.kind, emporia.device, emporia.preset, emporia.drill]);
  const animateHistory = chartAnimKey !== emporiaChartAnimKey && !reducedMotion();
  emporiaChartAnimKey = chartAnimKey;
  if (emporia.drill) {
    const date = new Date(emporia.drill.start);
    summary.append(document.createTextNode(resolution === 'HOURS'
      ? `Hourly detail for ${date.toLocaleDateString(undefined, {weekday: 'short', month: 'short', day: 'numeric'})} · ` : ''));
    if (resolution === 'DAYS') summary.append(document.createTextNode(`${date.toLocaleDateString(undefined, {month: 'long', year: 'numeric'})} · `));
    const back = button('Back', () => {
      emporia.drill = null;
      loadEmporia();
    });
    summary.append(back);
  } else if (buckets.length) {
    summary.textContent = totals.length > 1
      ? `${total.toFixed(1)} kWh · ${Math.min(totals.length, 12)}${totals.length > 12 ? '+' : ''} circuits`
      : `${total.toFixed(1)} kWh`;
  }
  const empty = emporia.busy ? 'Loading…'
    : emporia.series.length ? `The history database holds ${emporia.series.length} ${emporia.series.length === 1 ? 'series' : 'series'} but no samples fall inside this window.`
    : 'No usage data for this window.';
  chart.replaceChildren(...(buckets.length ? [emporiaChart(buckets, resolution, animateHistory)] : [element('p', empty, 'field-help')]));
  if (totals.length > 1) {
    const list = element('div', undefined, animateHistory ? 'circuit-list enter' : 'circuit-list');
    let fillIndex = 0;
    for (const [name, kwh] of totals) {
      const row = element('div', undefined, 'circuit-row');
      row.append(element('span', name, 'circuit-name'));
      const bar = element('span', undefined, 'circuit-bar');
      const fill = element('span', undefined, 'circuit-fill');
      fill.style.width = `${total > 0 ? (kwh / total) * 100 : 0}%`;
      if (animateHistory) fill.style.animationDelay = `${Math.min(fillIndex * 30, 300)}ms`;
      fillIndex++;
      bar.append(fill);
      row.append(bar, element('span', `${kwh.toFixed(1)} kWh · ${total > 0 ? ((kwh / total) * 100).toFixed(0) : 0}%`, 'circuit-total'));
      list.append(row);
    }
    circuits.append(list);
  }
}
$('#emporia-kind').onchange = event => {
  emporia.kind = event.target.value;
  emporia.device = '';
  emporia.drill = null;
  loadEmporia();
};
$('#emporia-device').onchange = event => {
  emporia.device = event.target.value;
  emporia.drill = null;
  loadEmporia();
};

loadCollapsedGroups();
loadVersion();
showSession().catch(error => { $('#notice').textContent = error.message; });
setInterval(refresh, 2000);
setInterval(() => {
  if (!emporia.busy && state.view === 'emporia' && state.session && !$('#emporia-view').hidden) loadEmporia();
}, 30_000);
// Returning to a hidden tab refreshes immediately instead of waiting for the next tick.
document.addEventListener('visibilitychange', () => { if (!document.hidden) refresh(true); });
