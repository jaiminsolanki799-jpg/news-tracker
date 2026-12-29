/* Front page: fills each edition card with its story count, age and latest headlines, and
   keeps them true for as long as the page stays open. */
(function () {
  'use strict';

  // Inside another site's frame theme.js shows a plain link instead of the page, and
  // nothing starts here.
  if (window.top !== window.self) return;

  const STALE_MS = 3 * 60 * 60 * 1000;
  const LATEST_COUNT = 3;
  // Same rules as the dashboards: look again when the reader comes back after five minutes,
  // and every quarter of an hour while the page simply stays on screen.
  const REFETCH_MS = 5 * 60 * 1000;
  const OPEN_TAB_REFETCH_MS = 15 * 60 * 1000;
  const FETCH_TIMEOUT_MS = 20 * 1000;
  const TICK_MS = 60 * 1000;

  const cards = Array.from(document.querySelectorAll('.edition[data-edition]'));
  // The last file that arrived for each card. A later check that fails keeps it.
  const loaded = new Map();
  let lastAttempt = 0;

  function plural(count, one, many) {
    return `${count} ${count === 1 ? one : many}`;
  }

  function ago(then, now) {
    const minutes = Math.floor((now - then) / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return `${plural(hours, 'hour', 'hours')} ago`;
    return `${plural(Math.floor(hours / 24), 'day', 'days')} ago`;
  }

  function setText(node, text) {
    if (node.textContent !== text) node.textContent = text;
  }

  function renderDateline() {
    const node = document.getElementById('dateline');
    if (!node) return;
    const parts = {};
    const format = new Intl.DateTimeFormat('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
    for (const part of format.formatToParts(new Date())) parts[part.type] = part.value;
    setText(node, `${parts.weekday}, ${parts.day} ${parts.month} ${parts.year}`);
  }

  async function fetchEdition(key) {
    const controller = new AbortController();
    const timer = window.setTimeout(() => controller.abort(), FETCH_TIMEOUT_MS);
    try {
      const response = await fetch(`data/${encodeURIComponent(key)}.json?t=${Date.now()}`, { cache: 'no-store', signal: controller.signal });
      if (!response.ok) return null;
      const data = await response.json();
      return data && typeof data === 'object' ? data : null;
    } catch (error) {
      return null;
    } finally {
      window.clearTimeout(timer);
    }
  }

  function headlines(data) {
    const items = Array.isArray(data.items) ? data.items : [];
    return items
      .map((item) => (item && typeof item.title === 'string' ? item.title.trim() : ''))
      .filter(Boolean);
  }

  function generatedAt(data) {
    const ms = typeof data.generated_at === 'string' ? Date.parse(data.generated_at) : NaN;
    return Number.isFinite(ms) ? ms : 0;
  }

  // As on the dashboards: one flaky feed is not worth a line here, but a whole section with
  // no working source is, and so is half of all the sources failing.
  function sourceTrouble(data) {
    const sources = (Array.isArray(data.sources) ? data.sources : []).filter((source) => source && typeof source === 'object');
    const failed = sources.filter((source) => source.ok !== true);
    const working = new Set(sources.filter((source) => source.ok === true).map((source) => source.group));
    const half = failed.length > 0 && failed.length * 2 >= sources.length;
    const deadSection = failed.some((source) => typeof source.group === 'string' && source.group && !working.has(source.group));
    return {
      half,
      note: half || deadSection ? ` · ${failed.length} of ${plural(sources.length, 'source', 'sources')} failed` : ''
    };
  }

  function metaText(generated, count, now, trouble) {
    if (!generated) return 'No stories yet · waiting for the first refresh';
    const stale = now - generated > STALE_MS;
    return `${plural(count, 'story', 'stories')} · ${stale ? 'last updated' : 'updated'} ${ago(generated, now)}${stale ? '' : trouble.note}`;
  }

  // `announce` is false for the once-a-minute re-wording, so that a screen reader hears a
  // real change and not "updated 13 min ago" after "updated 12 min ago".
  function renderEdition(card, data, announce) {
    const meta = card.querySelector('.edition-meta');
    const latest = card.querySelector('.edition-latest');
    if (!meta || !latest) return;
    meta.setAttribute('aria-live', announce ? 'polite' : 'off');
    if (!data) {
      setText(meta, 'Could not check for stories just now');
      return;
    }
    const titles = headlines(data);
    const generated = generatedAt(data);
    const now = Date.now();
    const trouble = sourceTrouble(data);
    setText(meta, metaText(generated, titles.length, now, trouble));
    meta.classList.toggle('is-stale', generated > 0 && (now - generated > STALE_MS || trouble.half));
    const top = titles.slice(0, LATEST_COUNT);
    const shown = Array.from(latest.children, (row) => row.textContent);
    if (shown.length === top.length && shown.every((title, index) => title === top[index])) return;
    latest.replaceChildren(...top.map((title) => {
      const row = document.createElement('li');
      row.textContent = title;
      return row;
    }));
  }

  function refresh() {
    lastAttempt = Date.now();
    renderDateline();
    for (const card of cards) {
      fetchEdition(card.dataset.edition).then((data) => {
        if (data) loaded.set(card, data);
        renderEdition(card, loaded.get(card) || null, true);
      });
    }
  }

  function refreshIfDue(after) {
    if (document.visibilityState === 'visible' && Date.now() - lastAttempt > after) refresh();
  }

  function tick() {
    renderDateline();
    for (const card of cards) {
      if (loaded.has(card)) renderEdition(card, loaded.get(card), false);
    }
    refreshIfDue(OPEN_TAB_REFETCH_MS);
  }

  function init() {
    refresh();
    // pageshow also covers a page put back by the browser's Back button without a reload.
    document.addEventListener('visibilitychange', () => refreshIfDue(REFETCH_MS));
    window.addEventListener('pageshow', () => refreshIfDue(REFETCH_MS));
    window.setInterval(tick, TICK_MS);
  }

  init();
})();
