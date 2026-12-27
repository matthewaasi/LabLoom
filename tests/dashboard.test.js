// Load the shipped dashboard into a fresh browser-like context for each test.
const test = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const fs = require('node:fs');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '../static/app.js'), 'utf8');
process.env.TZ = 'America/Chicago';
// One browser's localStorage, shared by every fresh dashboard() "page load".
const browserStorage = new Map();

function dashboard() {
  const elements = new Map();
  const document = {
    addEventListener() {},
    createElement(tag) {
      return { tagName: tag.toUpperCase(), children: [], dataset: {},
        append(...nodes) { this.children.push(...nodes); },
        setAttribute() {}, querySelector() { return null; }, classList: { toggle() {} } };
    },
    querySelectorAll() { return []; },
    querySelector(selector) {
      if (!elements.has(selector)) elements.set(selector, {
        elements: {password: {}}, replaceChildren() {}, classList: {toggle() {}}
      });
      return elements.get(selector);
    },
    body: {classList: {toggle() {}}}
  };
  const localStorage = {
    getItem: key => browserStorage.has(key) ? browserStorage.get(key) : null,
    setItem: (key, value) => browserStorage.set(key, String(value)),
    removeItem: key => browserStorage.delete(key),
  };
  const intervals = [];
  const context = vm.createContext({document, URLSearchParams, localStorage,
    setInterval(fn, ms) { const id = intervals.length + 1; intervals.push({id, fn, ms, cleared: false}); return id; },
    clearInterval(id) { const entry = intervals.find(item => item.id === id); if (entry) entry.cleared = true; },
    fetch: () => new Promise(() => {})});
  vm.runInContext(source, context);
  const app = vm.runInContext(`
    render = renderEmporia = () => {};
    state.session = state.historyEnabled = true;
    state.services = [{id: 'vue', kind: 'emporia_vue', snapshot: {status: 'online', metrics: {Power: '100 W'}}},
                      {id: 'plex', kind: 'plex', snapshot: {status: 'online'}}];
    state.metrics = {emporia_vue: [{id: 'power', label: 'Power'}]};
    ({state, emporia, loadSeries, loadEmporia, emporiaWindow, emporiaDrill, emporiaLiveSeries, showSession,
      unraidBuffers, $, card, ecovacsTitle, ecovacsPage, ecovacsIsCleaning, syncEcovacsMapTimer,
      scheduleActionDescription,
      isGroupCollapsed, toggleGroup, setApi(fn) { api = fn; }})
  `, context);
  return {...app, intervals};
}

test('overview groups collapse and expand independently', () => {
  const app = dashboard();
  assert.equal(app.isGroupCollapsed('Downloads'), false);
  app.toggleGroup('Downloads');
  assert.equal(app.isGroupCollapsed('Downloads'), true);
  assert.equal(app.isGroupCollapsed('Media'), false);
  app.toggleGroup('Downloads');
  assert.equal(app.isGroupCollapsed('Downloads'), false);
  app.toggleGroup('Media');
  assert.equal(app.isGroupCollapsed('Media'), true);
  assert.equal(app.isGroupCollapsed('Downloads'), false);
});

test('EcoVacs display values use Title Case', () => {
  const app = dashboard();
  assert.equal(app.ecovacsTitle('IDLE'), 'Idle');
  assert.equal(app.ecovacsTitle('normal'), 'Normal');
  assert.equal(app.ecovacsTitle('max_plus'), 'Max Plus');
  assert.equal(app.ecovacsTitle('vacuum_and_mop'), 'Vacuum And Mop');
  assert.equal(app.ecovacsTitle(''), null);
  assert.equal(app.ecovacsTitle(undefined), null);
});

test('EcoVacs schedule descriptions summarize each action kind', () => {
  const app = dashboard();
  assert.equal(app.scheduleActionDescription({kind: 'full', suction: 'max', passes: 2}), 'Full clean (Max, 2 passes)');
  assert.equal(app.scheduleActionDescription({kind: 'rooms', rooms: ['1', '3'], work_mode: 'mop'}), 'Clean 2 room(s) (Mop)');
  assert.equal(app.scheduleActionDescription({kind: 'scenario', qcid: '5510'}), 'Saved scenario 5510');
  assert.equal(app.scheduleActionDescription({kind: 'dock'}), 'Return to dock');
  assert.equal(app.scheduleActionDescription({kind: 'station', station: 'wash_mop'}), 'Station: Wash Mop');
});

test('EcoVacs map polls every 5s only while cleaning', () => {
  const app = dashboard();
  assert.equal(app.ecovacsIsCleaning('CLEANING'), true);
  assert.equal(app.ecovacsIsCleaning('IDLE'), false);
  assert.equal(app.ecovacsIsCleaning('PAUSED'), false);
  assert.equal(app.ecovacsIsCleaning(undefined), false);
  app.state.view = 'ecovacs';
  app.state.session = true;
  app.ecovacsPage.cleaning = false;
  app.syncEcovacsMapTimer();
  assert.equal(app.ecovacsPage.mapTimer, null);
  app.ecovacsPage.cleaning = true;
  app.syncEcovacsMapTimer();
  const started = app.intervals.filter(item => item.ms === 5000);
  assert.equal(started.length, 1);
  assert.equal(app.ecovacsPage.mapTimer, started[0].id);
  // Syncing again while already polling does not stack timers.
  app.syncEcovacsMapTimer();
  assert.equal(app.intervals.filter(item => item.ms === 5000).length, 1);
  app.ecovacsPage.cleaning = false;
  app.syncEcovacsMapTimer();
  assert.equal(app.ecovacsPage.mapTimer, null);
  assert.equal(started[0].cleared, true);
});

test('Emporia dashboard cards show their metrics', () => {
  const app = dashboard();
  const tags = (node, found = []) => {
    found.push(node.tagName);
    node.children.forEach(child => tags(child, found));
    return found;
  };
  const emporiaCard = app.card({id: 'vue', kind: 'emporia_vue', name: 'Vue', url: '',
    snapshot: {status: 'online', metrics: {Power: '100 W', 'Circuit breakdown': ['A 1 W']}}});
  assert.equal(tags(emporiaCard).includes('DL'), true);
  assert.equal(emporiaCard.children[0].children.at(-1).textContent, 'Online');
});

test('EcoVacs dashboard cards show status only, with no controls', () => {
  const app = dashboard();
  const classes = (node, found = []) => {
    if (node.className) found.push(node.className);
    node.children.forEach(child => classes(child, found));
    return found;
  };
  const tags = (node, found = []) => {
    found.push(node.tagName);
    node.children.forEach(child => tags(child, found));
    return found;
  };
  const card = app.card({id: 'bot', kind: 'ecovacs', name: 'EcoVacs T90 Pro Omni', url: '',
    snapshot: {status: 'online', metrics: {Battery: '100%', 'Robot state': 'Docked'}}});
  assert.equal(classes(card).includes('ecovacs-controls'), false);
  assert.equal(tags(card).includes('DL'), true);
  assert.equal(card.children[0].children.at(-1).textContent, 'Online');
  // The supplied artwork is for the map only; the card keeps the SVG badge.
  assert.equal(card.children[0].children[0].src, '/icons/ecovacs.svg');
});

test('sparklines expire, recover from errors and skip non-history services', async () => {
  const app = dashboard();
  let requests = 0;
  app.setApi(async url => {
    assert.equal(url, 'history?id=vue&hours=0.25');
    requests++;
    return requests === 2 ? {error: 'temporary'} : {series: {power: requests}};
  });
  await app.loadSeries();
  await app.loadSeries();
  assert.equal(requests, 1);
  app.state.seriesAt.vue = 0;
  await app.loadSeries();
  assert.equal(app.state.series.vue.power, 1);
  app.state.seriesAt.vue = 0;
  await app.loadSeries();
  assert.equal(app.state.series.vue.power, 3);
});

test('the live preset replays near-live power samples', async () => {
  const app = dashboard();
  let url = '';
  app.setApi(async request => {
    url = request;
    return {minutes: 30, devices: [], device_id: '', points: [{t: 1, w: 100}, {t: 2, w: 200}]};
  });
  app.emporia.preset = 'live';
  await app.loadEmporia();
  assert.equal(url, 'emporia/live?kind=emporia_vue&minutes=30');
  assert.deepEqual(app.emporia.live, [{t: 1, w: 100}, {t: 2, w: 200}]);
  // Switching back to an energy preset restores the bucketed window query.
  app.emporia.preset = 'today';
  await app.loadEmporia();
  assert.match(url, /^emporia\/history\?kind=emporia_vue&resolution=HOURS&start=/);
  // The cleared array is created inside the app's vm context; deepStrictEqual
  // rejects it as a different realm's Array even when empty, so check length.
  assert.equal(app.emporia.live.length, 0);
});

test('live circuit colors and filters survive refreshed samples and stay scoped to the monitor', async () => {
  const app = dashboard();
  const circuit = (id, w) => ({id, name: id, points: [{t: 1, w}]});
  app.setApi(async () => ({device_id: 'V1', circuits: [circuit('branch:2', 40), circuit('branch:3', 20)]}));
  await app.loadEmporia();
  const before = app.emporiaLiveSeries();
  before.hidden.add('branch:2');
  const color = before.series[0].color;
  app.setApi(async () => ({device_id: 'V1', circuits: [circuit('branch:1', 5), circuit('branch:2', 70)]}));
  await app.loadEmporia();
  const after = app.emporiaLiveSeries();
  assert.equal(after.series[1].color, color);
  assert.notEqual(after.series[0].color, color);
  assert.equal(after.series[1].points[0].w, 70);
  assert.equal(after.hidden.has('branch:2'), true);

  app.setApi(async () => ({device_id: 'V2', circuits: [circuit('branch:2', 25)]}));
  await app.loadEmporia();
  assert.equal(app.emporiaLiveSeries().hidden.has('branch:2'), false);
});

test('vue live circuit choices survive a reload, but evse choices do not', async () => {
  browserStorage.clear();
  const circuit = (id, w) => ({id, name: id, points: [{t: 1, w}]});
  const first = dashboard();
  first.setApi(async () => ({device_id: 'V1', circuits: [circuit('branch:2', 40), circuit('branch:3', 20)]}));
  await first.loadEmporia();
  first.emporiaLiveSeries().hidden.add('branch:2');
  first.emporiaLiveSeries();
  // A fresh page load: new in-memory filters, same browser storage.
  const second = dashboard();
  second.setApi(async () => ({device_id: 'V1', circuits: [circuit('branch:2', 40), circuit('branch:3', 20)]}));
  await second.loadEmporia();
  assert.equal(second.emporiaLiveSeries().hidden.has('branch:2'), true);
  assert.equal(second.emporiaLiveSeries().hidden.has('branch:3'), false);

  second.state.services.push({id: 'evse', kind: 'emporia_evse', snapshot: {status: 'online'}});
  second.emporia.kind = 'emporia_evse';
  second.setApi(async () => ({device_id: 'E1', circuits: [circuit('branch:2', 25)]}));
  await second.loadEmporia();
  second.emporiaLiveSeries().hidden.add('branch:2');
  second.emporiaLiveSeries();
  second.emporia.liveFilters.clear();
  assert.equal(second.emporiaLiveSeries().hidden.has('branch:2'), false);
});

test('drills use local exclusive calendar boundaries', () => {
  const app = dashboard();
  app.setApi(async () => ({}));
  for (const [month, day, hours] of [[2, 10, 23], [10, 3, 25]]) {
    app.emporia.drill = null;
    app.emporia.preset = 'month';
    app.emporiaDrill(new Date(2024, month, day).getTime());
    const window = app.emporiaWindow();
    assert.equal(window.end - window.start, hours * 3600000);
  }
  app.emporia.drill = null;
  app.emporia.preset = 'year';
  app.emporiaDrill(new Date(2024, 1, 1).getTime());
  assert.equal(app.emporiaWindow().end, new Date(2024, 2, 1).getTime());
});

test('late history responses cannot replace a newer range or device', async () => {
  const app = dashboard();
  let finish;
  app.setApi(() => new Promise(resolve => { finish = resolve; }));
  app.emporia.preset = 'month';
  const old = app.loadEmporia();
  app.emporia.preset = 'today';
  app.setApi(async () => ({device_id: 'B', series: ['today']}));
  await app.loadEmporia();
  finish({device_id: 'A', series: ['month']});
  await old;
  assert.equal(app.emporia.device, 'B');
  assert.equal(app.emporia.series[0], 'today');
});

test('session loss clears the host banner and invalidates pending history', async () => {
  const app = dashboard();
  app.unraidBuffers.cpu = [[1, 25], [2, 50]];
  let finish;
  app.setApi(() => new Promise(resolve => { finish = resolve; }));
  const old = app.loadSeries();
  app.setApi(async () => ({authenticated: false, configured: true}));
  await app.showSession();
  finish({series: {power: 1}});
  await old;
  assert.equal(app.unraidBuffers.cpu.length, 0);
  assert.equal(app.$('#unraid-banner').hidden, true);
  assert.equal(Object.keys(app.state.series).length, 0);
});
