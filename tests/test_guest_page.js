/*
 * The guest page must never throw away its only way to switch off (the stored session id).
 *
 * Runs the page's own script from guest.html against a stand-in browser: no network, no
 * Stripe. Run with:  node tests/test_guest_page.js
 */
'use strict';

const assert = require('node:assert');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const PAGE = path.join(__dirname, '..', 'custom_components', 'sauna_pay', 'frontend', 'guest.html');
const SCRIPT = fs
  .readFileSync(PAGE, 'utf8')
  .replace(/\r\n/g, '\n') // a Windows checkout has CRLF
  .match(/<script nonce="__NONCE__">\n([\s\S]*?)\n<\/script>/)[1];
const STORE = 'sauna_pay_session';
const STATE = {
  currency: 'dkk',
  max_minutes: 90,
  minimum_minor: 250,
  open: true,
  units: [{ id: 'sauna', label: 'Sauna', busy: false, available: true, min_minutes: 10, max_minutes: 90, step_minutes: 5, full_per_minute_minor: 37.5, min_load: 1, temperature: null }],
};
const session = (status, more) => ({
  id: 'abc', unit: 'sauna', status, settled: status !== 'active' && status !== 'pending', max_minutes: 30, temperature: null,
  price_minor: 37.5, currency: 'dkk', hold_minor: 1125, started_at: 1000, ends_at: 2800, stopped_at: null, now: 1600,
  minutes_used: 10, unbilled_seconds: 0, amount_minor: 375, stop_reason: status === 'finished' ? 'guest' : null, ...more,
});
const answer = (status, body) => ({ ok: status < 400, status, json: async () => body });
const refusal = (status, code) => answer(status, { error: code, message: `server: ${code}` });
const NO_NETWORK = () => { throw new TypeError('Failed to fetch'); };

/* A page in a stand-in browser. `routes` maps "GET /state" and so on to what the server answers. */
function open({ stored, search = '', routes }) {
  const node = (tag) => ({
    tag, nodeType: 1, children: [], attrs: {}, listeners: {}, className: '', textContent: null,
    setAttribute(k, v) { this.attrs[k] = v; },
    addEventListener(type, fn) { this.listeners[type] = fn; },
    append(...items) { this.children.push(...items); },
    prepend(...items) { this.children.unshift(...items); },
    replaceChildren(...items) { this.children = items; },
    remove() {},
  });
  const app = node('main');
  const store = new Map(stored ? [[STORE, stored]] : []);
  const calls = [];
  const timers = [];
  const page = {
    app, store, calls, routes,
    text() {
      const read = (n) => (n.nodeType === 3 ? n.text : (n.textContent != null ? n.textContent : n.children.map(read).join(' ')));
      return read(app);
    },
    buttons() {
      const found = [];
      const walk = (n) => { if (n.nodeType !== 1) return; if (n.tag === 'button') found.push(n); n.children.forEach(walk); };
      walk(app);
      return found;
    },
    async click(label) {
      const button = page.buttons().find((b) => b.children.some((c) => c.nodeType === 3 && c.text.startsWith(label)));
      assert.ok(button, `no button "${label}" in: ${page.text()}`);
      button.listeners.click();
      await page.settle();
    },
    async poll() { // what the page does by itself every few seconds
      for (const fn of timers.slice()) await fn();
      await page.settle();
    },
    async settle() { for (let i = 0; i < 20; i += 1) await new Promise((done) => setImmediate(done)); },
  };
  const context = {
    document: {
      getElementById: (id) => (id === 'cfg' ? { textContent: JSON.stringify({ api: '/api/sauna_pay/key', publishableKey: 'pk_test_x' }) } : id === 'app' ? app : null),
      createElement: node,
      createTextNode: (text) => ({ nodeType: 3, text }),
      querySelector: () => null,
    },
    window: { scrollTo() {} },
    localStorage: { getItem: (k) => (store.has(k) ? store.get(k) : null), setItem: (k, v) => store.set(k, String(v)), removeItem: (k) => store.delete(k) },
    location: { search, pathname: '/sauna-pay/key', origin: 'https://example.test' },
    history: { replaceState() { context.location.search = ''; } },
    fetch: async (url, options) => {
      const call = `${(options && options.method) || 'GET'} ${url.replace('/api/sauna_pay/key', '')}`;
      calls.push(call);
      const route = page.routes[call];
      assert.ok(route, `unexpected request ${call}`);
      return route();
    },
    setInterval: (fn) => timers.push(fn),
    clearInterval: () => { timers.length = 0; },
    URLSearchParams, Intl, Date, Math, JSON, Promise, console,
  };
  vm.runInNewContext(SCRIPT, context);
  return page;
}

const CASES = {
  async 'a reload while the network is down keeps the id, and SLUK works when it is back'() {
    const page = open({ stored: 'abc', routes: { 'GET /state': NO_NETWORK } });
    await page.settle();
    assert.match(page.text(), /Det lykkedes ikke/);
    assert.strictEqual(page.store.get(STORE), 'abc');
    page.routes = {
      'GET /state': () => answer(200, STATE),
      'GET /sessions/abc': () => answer(200, session('active')),
      'POST /sessions/abc/stop': () => answer(200, session('finished')),
    };
    await page.click('Prøv igen');
    assert.match(page.text(), /Sauna kører/);
    assert.strictEqual(page.store.get(STORE), 'abc');
    await page.click('SLUK');
    assert.ok(page.calls.includes('POST /sessions/abc/stop'));
    assert.match(page.text(), /Tak for denne gang/);
    assert.strictEqual(page.store.has(STORE), false); // the server said finished
  },

  async 'a server that is not ready keeps the id'() {
    const page = open({ stored: 'abc', routes: { 'GET /state': () => refusal(503, 'not_loaded') } });
    await page.settle();
    assert.strictEqual(page.store.get(STORE), 'abc');
    page.routes = { 'GET /state': () => answer(404, null) }; // a bare "not here", without a word about the session
    await page.click('Prøv igen');
    assert.strictEqual(page.store.get(STORE), 'abc');
  },

  async 'only the server saying that the session does not exist removes the id'() {
    const page = open({
      stored: 'abc',
      routes: { 'GET /state': () => answer(200, STATE), 'GET /sessions/abc': () => refusal(404, 'not_found') },
    });
    await page.settle();
    assert.strictEqual(page.store.has(STORE), false);
    assert.match(page.text(), /Start sauna/);
    assert.match(page.text(), /Maks\. 1 t 30 min\./); // the real maximum, not a fixed text
  },

  async 'a lost answer to the start still leads to the SLUK button'() {
    let confirmed = false;
    const page = open({
      search: '?session=abc', // back from the bank, in a browser that never stored the id
      routes: {
        'GET /state': () => answer(200, STATE),
        'GET /sessions/abc': () => answer(200, session(confirmed ? 'active' : 'pending', confirmed ? {} : { started_at: null, ends_at: null })),
        'POST /sessions/abc/confirm': () => { confirmed = true; return NO_NETWORK(); }, // the heater started, the answer never came
      },
    });
    await page.settle();
    assert.strictEqual(page.store.get(STORE), 'abc');
    assert.match(page.text(), /Sauna kører/);
    assert.match(page.text(), /mindst 2,50/); // the least that is charged is said
    assert.ok(page.buttons().some((b) => b.children[0].text.startsWith('SLUK')));
  },

  async 'no answer at all after paying keeps the id and offers to try again'() {
    const page = open({
      search: '?session=abc',
      routes: {
        'GET /state': () => answer(200, STATE),
        'GET /sessions/abc': () => answer(200, session('pending', { started_at: null, ends_at: null })),
        'POST /sessions/abc/confirm': NO_NETWORK,
      },
    });
    await page.settle();
    page.routes['GET /sessions/abc'] = NO_NETWORK;
    await page.settle();
    assert.strictEqual(page.store.get(STORE), 'abc');
    page.routes = { ...page.routes, 'GET /sessions/abc': NO_NETWORK, 'POST /sessions/abc/confirm': NO_NETWORK };
    await page.click('Prøv igen');
    assert.match(page.text(), /Det lykkedes ikke/);
    assert.strictEqual(page.store.get(STORE), 'abc');
    page.routes = {
      'GET /sessions/abc': () => answer(200, session('active')),
      'POST /sessions/abc/confirm': () => answer(200, session('active')),
    };
    await page.click('Prøv igen');
    assert.match(page.text(), /Sauna kører/);
  },

  async 'a start the server gave up removes the id and says that nothing is charged'() {
    const page = open({
      search: '?session=abc',
      routes: {
        'GET /state': () => answer(200, STATE),
        'GET /sessions/abc': () => answer(200, session('cancelled', { started_at: null, ends_at: null })),
        'POST /sessions/abc/confirm': () => refusal(502, 'start_failed'),
      },
    });
    page.routes['GET /sessions/abc'] = (() => {
      let asked = 0;
      return () => answer(200, session(asked++ ? 'cancelled' : 'pending', { started_at: null, ends_at: null }));
    })();
    await page.settle();
    assert.match(page.text(), /server: start_failed/);
    assert.match(page.text(), /frigives de automatisk/);
    assert.strictEqual(page.store.has(STORE), false);
  },

  async 'a failed SLUK keeps the id, and the page notices when the session has ended'() {
    const page = open({
      stored: 'abc',
      routes: {
        'GET /state': () => answer(200, STATE),
        'GET /sessions/abc': () => answer(200, session('active')),
        'POST /sessions/abc/stop': NO_NETWORK,
      },
    });
    await page.settle();
    await page.click('SLUK');
    assert.match(page.text(), /Ingen forbindelse/);
    assert.match(page.text(), /Sauna kører/);
    assert.strictEqual(page.store.get(STORE), 'abc');
    page.routes['GET /sessions/abc'] = NO_NETWORK;
    await page.poll(); // offline: it keeps counting and keeps the id
    assert.strictEqual(page.store.get(STORE), 'abc');
    page.routes['GET /sessions/abc'] = () => answer(200, session('finished', { stop_reason: 'max_time' }));
    await page.poll();
    assert.match(page.text(), /Maks\. tid blev nået/);
    assert.strictEqual(page.store.has(STORE), false);
  },

  async 'an abandoned reservation is given back, and its id only goes when the server has answered'() {
    const routes = {
      'GET /state': () => answer(200, STATE),
      'GET /sessions/abc': () => answer(200, session('pending', { started_at: null, ends_at: null })),
      'POST /sessions/abc/cancel': NO_NETWORK,
    };
    let page = open({ stored: 'abc', routes });
    await page.settle();
    assert.strictEqual(page.store.get(STORE), 'abc'); // no answer: tried again at the next visit
    page = open({ stored: 'abc', routes: { ...routes, 'POST /sessions/abc/cancel': () => answer(200, session('cancelled')) } });
    await page.settle();
    assert.strictEqual(page.store.has(STORE), false);
    // "cancel" refused because the heater had started meanwhile: the guest gets the SLUK button
    let started = false;
    page = open({
      stored: 'abc',
      routes: {
        'GET /state': () => answer(200, STATE),
        'GET /sessions/abc': () => answer(200, started ? session('active') : session('pending', { started_at: null, ends_at: null })),
        'POST /sessions/abc/cancel': () => { started = true; return refusal(400, 'not_pending'); },
      },
    });
    await page.settle();
    assert.match(page.text(), /Sauna kører/);
    assert.strictEqual(page.store.get(STORE), 'abc');
  },
};

(async () => {
  let failed = 0;
  for (const [name, run] of Object.entries(CASES)) {
    try {
      await run();
      console.log(`ok - ${name}`);
    } catch (err) {
      failed += 1;
      console.log(`FAILED - ${name}\n${err && err.stack ? err.stack : err}`);
    }
  }
  console.log(`${Object.keys(CASES).length - failed} of ${Object.keys(CASES).length} passed`);
  process.exit(failed ? 1 : 0);
})();
