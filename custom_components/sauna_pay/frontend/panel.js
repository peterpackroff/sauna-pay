/*
 * Sauna Pay: admin panel (history and "Match forbrug").
 * A plain web component: no build step, no external files. Loaded by Home Assistant
 * as a custom panel, which sets `hass`, `narrow`, `route` and `panel` on the element.
 * Colours and shapes come from Home Assistant's theme variables only.
 */
const LOCALE = 'da-DK';
const REFRESH_MS = 30000;
const SETTINGS_PATH = 'Settings \u2192 Devices & services \u2192 Sauna Pay \u2192 Configure';

const STOP_REASONS = {
  guest: 'G\u00e6sten trykkede Sluk',
  max_time: 'Maks. tid n\u00e5et',
  device_off: 'Enheden blev slukket',
  admin: 'Stoppet af administrator',
  shutdown: 'Home Assistant lukkede ned',
  disabled: 'Sauna Pay blev sl\u00e5et fra',
  removed: 'Sauna Pay blev fjernet',
};

const MENU_ICON = 'M3,6H21V8H3V6M3,11H21V13H3V11M3,16H21V18H3V16Z';

const STYLE = `
  :host {
    display: block;
    min-height: 100%;
    box-sizing: border-box;
    background: var(--primary-background-color);
    color: var(--primary-text-color);
  }
  * { box-sizing: border-box; }
  header {
    display: flex;
    align-items: center;
    gap: var(--ha-space-2, 8px);
    height: var(--header-height, 56px);
    padding: 0 var(--ha-space-4, 16px);
    background: var(--app-header-background-color);
    color: var(--app-header-text-color, var(--text-primary-color));
  }
  header h1 {
    flex: 1;
    margin: 0;
    font-size: var(--ha-font-size-xl, 20px);
    font-weight: var(--ha-font-weight-normal, 400);
  }
  header button {
    background: none;
    border: none;
    color: inherit;
    font: inherit;
    cursor: pointer;
    padding: var(--ha-space-2, 8px);
  }
  header button svg { display: block; width: 24px; height: 24px; fill: currentColor; }
  main { padding: var(--ha-space-4, 16px); display: grid; gap: var(--ha-space-4, 16px); }
  .cards {
    display: grid;
    gap: var(--ha-space-4, 16px);
    grid-template-columns: repeat(auto-fit, minmax(300px, 1fr));
    align-items: start;
  }
  .card {
    background: var(--ha-card-background, var(--card-background-color));
    border-radius: var(--ha-card-border-radius, 12px);
    border: var(--ha-card-border-width, 1px) solid var(--ha-card-border-color, var(--divider-color));
    box-shadow: var(--ha-card-box-shadow, none);
    padding: var(--ha-space-4, 16px);
    min-width: 0;
  }
  .card h2 {
    margin: 0 0 var(--ha-space-2, 8px);
    font-family: var(--ha-card-header-font-family, inherit);
    font-size: var(--ha-card-header-font-size, 24px);
    font-weight: var(--ha-font-weight-normal, 400);
    color: var(--ha-card-header-color, var(--primary-text-color));
  }
  .muted, dt, th { color: var(--secondary-text-color); }
  dl { margin: 0; }
  .row {
    display: flex;
    justify-content: space-between;
    gap: var(--ha-space-4, 16px);
    padding: var(--ha-space-1, 4px) 0;
  }
  dt, dd { margin: 0; }
  dd { text-align: right; overflow-wrap: anywhere; }
  p { margin: var(--ha-space-2, 8px) 0; }
  .actions { display: flex; gap: var(--ha-space-2, 8px); margin-top: var(--ha-space-4, 16px); flex-wrap: wrap; }
  .actions button {
    font: inherit;
    cursor: pointer;
    border: none;
    border-radius: var(--mdc-shape-small, 4px);
    padding: var(--ha-space-2, 8px) var(--ha-space-4, 16px);
    background: var(--primary-color);
    color: var(--text-primary-color);
  }
  .actions button.text {
    background: none;
    color: var(--primary-color);
  }
  .actions button:disabled {
    cursor: default;
    background: var(--disabled-color);
    color: var(--text-primary-color);
  }
  .actions button.text:disabled { background: none; color: var(--disabled-text-color); }
  .compare { width: 100%; border-collapse: collapse; margin-top: var(--ha-space-2, 8px); }
  .compare td, .compare th { padding: var(--ha-space-1, 4px) 0; text-align: right; }
  .compare td:first-child, .compare th:first-child { text-align: left; }
  .error { color: var(--error-color); }
  .scroll { overflow-x: auto; }
  table.history { width: 100%; border-collapse: collapse; }
  table.history th, table.history td {
    padding: var(--ha-space-2, 8px);
    text-align: left;
    border-bottom: 1px solid var(--divider-color);
    white-space: nowrap;
  }
  table.history th.n, table.history td.n { text-align: right; }
  table.history td.why { white-space: normal; }
`;

const esc = (value) =>
  String(value ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

const isNum = (v) => typeof v === 'number' && Number.isFinite(v);

const num = (value, max = 2) =>
  isNum(value) ? new Intl.NumberFormat(LOCALE, { maximumFractionDigits: max }).format(value) : '\u2013';

const money = (minor, currency) => {
  if (!isNum(minor)) return '\u2013';
  try {
    return new Intl.NumberFormat(LOCALE, {
      style: 'currency',
      currency: String(currency || 'dkk').toUpperCase(),
    }).format(minor / 100);
  } catch (err) {
    return `${num(minor / 100, 2)} kr.`;
  }
};

const when = (epochSeconds) =>
  isNum(epochSeconds)
    ? new Intl.DateTimeFormat(LOCALE, { dateStyle: 'short', timeStyle: 'short' }).format(new Date(epochSeconds * 1000))
    : '\u2013';

// The server names its errors by a key in the translation files (`exceptions`). When Home
// Assistant has that text in the administrator's language it is used; otherwise the
// server's own text is shown.
const errorText = (err, hass) => {
  if (err && err.translation_key && hass && typeof hass.localize === 'function') {
    try {
      const text = hass.localize(
        `component.${err.translation_domain || 'sauna_pay'}.exceptions.${err.translation_key}.message`,
        err.translation_placeholders || {},
      );
      if (text) return String(text);
    } catch (ignored) {
      // fall through to the server's own text
    }
  }
  return err && err.message ? String(err.message) : 'Noget gik galt. Pr\u00f8v igen.';
};

class SaunaPayPanel extends HTMLElement {
  constructor() {
    super();
    this._hass = null;
    this._narrow = false;
    this._data = null;
    this._error = null;
    this._ticket = 0;
    this._match = {};
    this._timer = null;
    this._lastHtml = null;

    this._root = this.attachShadow({ mode: 'open' });
    this._root.innerHTML = `
      <style>${STYLE}</style>
      <header>
        <button type="button" id="menu" data-action="menu" aria-label="Menu" hidden>
          <svg viewBox="0 0 24 24" aria-hidden="true"><path d="${MENU_ICON}"></path></svg>
        </button>
        <h1>Sauna Pay</h1>
        <button type="button" data-action="refresh">Opdat\u00e9r</button>
      </header>
      <main id="content"></main>`;
    this._content = this._root.getElementById('content');
    this._menu = this._root.getElementById('menu');
    this._root.addEventListener('click', (ev) => this._onClick(ev));
    this._render();
  }

  // ------------------------------------------------------------ Home Assistant API

  set hass(hass) {
    const first = !this._hass;
    this._hass = hass;
    this._syncMenu();
    if (first) {
      this._loadTexts();
      this._load();
    }
  }

  get hass() {
    return this._hass;
  }

  set narrow(value) {
    this._narrow = Boolean(value);
    this._syncMenu();
  }

  get narrow() {
    return this._narrow;
  }

  set route(_value) {}

  set panel(_value) {}

  connectedCallback() {
    this._timer = setInterval(() => {
      if (!document.hidden) this._load();
    }, REFRESH_MS);
    if (this._hass && !this._data) this._load();
  }

  disconnectedCallback() {
    clearInterval(this._timer);
    this._timer = null;
  }

  // ------------------------------------------------------------------- data

  async _loadTexts() {
    // the error texts in the administrator's language; without them the server's text is shown
    try {
      if (typeof this._hass.loadBackendTranslation === 'function') {
        await this._hass.loadBackendTranslation('exceptions', 'sauna_pay');
      }
    } catch (ignored) {
      // nothing to do
    }
  }

  async _load() {
    if (!this._hass) return;
    const ticket = ++this._ticket;
    try {
      const data = await this._hass.callWS({ type: 'sauna_pay/overview' });
      if (ticket !== this._ticket) return;
      this._data = data;
      this._error = null;
    } catch (err) {
      if (ticket !== this._ticket) return;
      this._error = errorText(err, this._hass);
    }
    this._render();
  }

  async _runMatch(unit, apply) {
    const previous = this._match[unit];
    this._match[unit] = apply ? { ...previous, status: 'applying', error: null } : { status: 'loading' };
    this._render();
    try {
      const result = await this._hass.callWS({ type: 'sauna_pay/match_consumption', unit, apply });
      this._match[unit] = { status: apply ? 'done' : 'ready', result };
      if (apply) {
        // The integration reloads itself when its settings change: look again shortly.
        setTimeout(() => this._load(), 2000);
        setTimeout(() => this._load(), 6000);
      }
    } catch (err) {
      this._match[unit] = apply && previous && previous.result
        ? { status: 'ready', result: previous.result, error: errorText(err, this._hass) }
        : { status: 'error', error: errorText(err, this._hass) };
    }
    this._render();
  }

  // --------------------------------------------------------------------- events

  _onClick(ev) {
    const el = ev.target && ev.target.closest ? ev.target.closest('[data-action]') : null;
    if (!el || el.disabled) return;
    const { action, unit } = el.dataset;
    if (action === 'menu') {
      this.dispatchEvent(new CustomEvent('hass-toggle-menu', { bubbles: true, composed: true }));
    } else if (action === 'refresh') {
      this._load();
    } else if (action === 'match') {
      this._runMatch(unit, false);
    } else if (action === 'apply') {
      this._runMatch(unit, true);
    } else if (action === 'close') {
      delete this._match[unit];
      this._render();
    }
  }

  _syncMenu() {
    const show = this._narrow || (this._hass && this._hass.dockedSidebar === 'always_hidden');
    this._menu.hidden = !show;
  }

  // ------------------------------------------------------------------ rendering

  _render() {
    const html = this._html();
    if (html === this._lastHtml) return;
    this._lastHtml = html;
    this._content.innerHTML = html;
  }

  _html() {
    const banner = this._error
      ? `<div class="card error" role="alert">${esc(this._error)}</div>`
      : '';
    if (!this._data) {
      return banner || '<div class="card muted">Henter\u2026</div>';
    }
    const { units, history } = this._data;
    const labels = Object.fromEntries(units.map((u) => [u.unit, u.label]));
    const cards = units.length
      ? `<section class="cards">${units.map((u) => this._unitCard(u)).join('')}</section>`
      : `<div class="card"><p>Der er ikke sat nogen enheder op. V\u00e6lg sauna eller infrar\u00f8d under ${esc(SETTINGS_PATH)}.</p></div>`;
    return `${banner}${cards}${this._historyCard(history, labels)}`;
  }

  _row(label, value) {
    return `<div class="row"><dt>${esc(label)}</dt><dd>${value}</dd></div>`;
  }

  _unitCard(u) {
    const lowKw = isNum(u.power_kw) && isNum(u.min_load_percent) ? (u.power_kw * u.min_load_percent) / 100 : null;
    const span = u.temperature;
    const rows = [
      this._row('Fuld effekt', `${num(u.power_kw)} kW`),
      this._row('Forbrug ved laveste temperatur', `${num(u.min_load_percent, 1)} % = ${num(lowKw)} kW`),
      this._row(
        'Temperatur',
        span ? `${num(span.min, 0)}\u2013${num(span.max, 0)} \u00b0C` : 'Ingen temperaturstyring (altid fuld effekt)',
      ),
      this._row('Str\u00f8mpris nu (inkl. afgifter)', isNum(u.price_kwh) ? `${num(u.price_kwh)} kr/kWh` : 'Kan ikke hentes'),
      this._row('Till\u00e6g', `${num(u.markup_percent, 1)} %`),
      this._row(
        'Pris pr. minut ved fuld effekt',
        isNum(u.per_minute_full_minor) ? `${num(u.per_minute_full_minor, 1)} \u00f8re` : 'Ukendt',
      ),
      this._row('Forbrugssensor', u.energy_entity ? `<code>${esc(u.energy_entity)}</code>` : 'Ikke valgt'),
      this._row('Sessioner med m\u00e5lt forbrug', num(u.samples, 0)),
    ].join('');

    let hint = '';
    if (!u.energy_entity) {
      hint = `<p class="muted">Der er ikke valgt en forbrugssensor for ${esc(u.label)}. V\u00e6lg en sensor med kWh eller W under ${esc(SETTINGS_PATH)}, s\u00e5 m\u00e5les forbruget ved hver session.</p>`;
    } else if (!u.samples) {
      hint = '<p class="muted">Der er endnu ingen sessioner med m\u00e5lt forbrug (mindst 5 minutter). K\u00f8r en session, s\u00e5 kan du matche forbruget.</p>';
    }
    if (u.active) {
      hint += `<p class="muted">${esc(u.label)} er i brug lige nu.</p>`;
    }

    return `
      <article class="card">
        <h2>${esc(u.label)}</h2>
        <dl>${rows}</dl>
        ${hint}
        ${this._matchHtml(u)}
      </article>`;
  }

  _matchHtml(u) {
    const state = this._match[u.unit];
    const matchButton = `<button type="button" data-action="match" data-unit="${esc(u.unit)}"${
      u.samples && !(state && state.status === 'loading') ? '' : ' disabled'
    }>Match forbrug</button>`;
    if (!state) {
      return `<div class="actions">${matchButton}</div>`;
    }
    if (state.status === 'loading') {
      return `<div class="actions">${matchButton}</div><p class="muted">Beregner\u2026</p>`;
    }
    if (state.status === 'error') {
      return `<div class="actions">${matchButton}</div><p class="error">${esc(state.error)}</p>`;
    }

    const r = state.result;
    if (!r) {
      return `<div class="actions">${matchButton}</div><p class="muted">Beregner\u2026</p>`;
    }
    const message = `<p>${esc(r.message)}</p>`;
    if (state.status === 'done' || r.applied) {
      return `${message}<div class="actions"><button type="button" class="text" data-action="close" data-unit="${esc(u.unit)}">Luk</button></div>`;
    }

    const changed =
      r.suggested.power_kw !== r.current.power_kw || r.suggested.min_load_percent !== r.current.min_load_percent;
    const compare = r.samples_used
      ? `<table class="compare">
          <tr><th></th><th>F\u00f8r</th><th>Efter</th></tr>
          <tr><td>Fuld effekt</td><td>${num(r.current.power_kw)} kW</td><td>${num(r.suggested.power_kw)} kW</td></tr>
          <tr><td>Forbrug ved laveste temperatur</td><td>${num(r.current.min_load_percent, 1)} %</td><td>${num(r.suggested.min_load_percent, 1)} %</td></tr>
        </table>`
      : '';
    const busy = state.status === 'applying';
    const canApply = r.samples_used > 0 && changed && !u.active && !busy;
    const busyNote = u.active && r.samples_used > 0 && changed
      ? `<p class="muted">Kan f\u00f8rst anvendes, n\u00e5r ${esc(u.label)} ikke er i brug.</p>`
      : '';
    const failure = state.error ? `<p class="error">${esc(state.error)}</p>` : '';
    const apply = changed && r.samples_used
      ? `<button type="button" data-action="apply" data-unit="${esc(u.unit)}"${canApply ? '' : ' disabled'}>${busy ? 'Anvender\u2026' : 'Anvend'}</button>`
      : '';
    return `${message}${compare}${busyNote}${failure}
      <div class="actions">${apply}<button type="button" class="text" data-action="close" data-unit="${esc(u.unit)}">Annuller</button></div>`;
  }

  _historyCard(history, labels) {
    if (!history.length) {
      return '<section class="card"><h2>Historik</h2><p class="muted">Der er ikke k\u00f8rt nogen sessioner endnu.</p></section>';
    }
    const rows = history
      .map((h) => {
        const running = h.status === 'active';
        const avgKw = isNum(h.kwh_used) && h.minutes_used > 0 ? h.kwh_used / (h.minutes_used / 60) : null;
        let why = running ? 'K\u00f8rer nu' : STOP_REASONS[h.stop_reason] || h.stop_reason || '\u2013';
        if (!running && !h.settled) why += ' \u00b7 betaling afventer';
        return `<tr>
          <td>${esc(when(h.started_at))}</td>
          <td>${esc(labels[h.unit] || h.unit)}</td>
          <td class="n">${running ? '\u2013' : num(h.minutes_used, 0)}</td>
          <td class="n">${isNum(h.temperature) ? `${num(h.temperature, 0)} \u00b0C` : '\u2013'}</td>
          <td class="n">${num(h.kwh_used, 3)}</td>
          <td class="n">${num(avgKw, 2)}</td>
          <td class="n">${running ? '\u2013' : esc(money(h.charged_minor, h.currency))}</td>
          <td class="why">${esc(why)}</td>
          <td>${esc(h.payment_intent_id || '\u2013')}</td>
        </tr>`;
      })
      .join('');
    return `<section class="card">
      <h2>Historik</h2>
      <div class="scroll">
        <table class="history">
          <thead><tr>
            <th>Tidspunkt</th><th>Enhed</th><th class="n">Minutter</th><th class="n">Grader</th>
            <th class="n">M\u00e5lt kWh</th><th class="n">M\u00e5lt kW i gennemsnit</th><th class="n">Betalt</th><th>\u00c5rsag til stop</th><th>Stripe-betaling</th>
          </tr></thead>
          <tbody>${rows}</tbody>
        </table>
      </div>
    </section>`;
  }
}

if (!customElements.get('sauna-pay-panel')) {
  customElements.define('sauna-pay-panel', SaunaPayPanel);
}
