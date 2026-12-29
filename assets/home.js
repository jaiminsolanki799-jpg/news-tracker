/* Front page: fills each edition card with its story count, age and latest headlines. */
(function () {
  'use strict';

  const STALE_MS = 3 * 60 * 60 * 1000;
  const LATEST_COUNT = 3;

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

  function renderDateline() {
    const node = document.getElementById('dateline');
    if (!node) return;
    const parts = {};
    const format = new Intl.DateTimeFormat('en-GB', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
    for (const part of format.formatToParts(new Date())) parts[part.type] = part.value;
    node.textContent = `${parts.weekday}, ${parts.day} ${parts.month} ${parts.year}`;
  }

  async function fetchEdition(key) {
    try {
      const response = await fetch(`data/${encodeURIComponent(key)}.json?t=${Date.now()}`, { cache: 'no-store' });
      if (!response.ok) return null;
      const data = await response.json();
      return data && typeof data === 'object' ? data : null;
    } catch (error) {
      return null;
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

  function metaText(generated, count, now) {
    if (!generated) return 'No stories yet · waiting for the first refresh';
    const updated = now - generated > STALE_MS ? 'last updated' : 'updated';
    return `${plural(count, 'story', 'stories')} · ${updated} ${ago(generated, now)}`;
  }

  function renderEdition(card, data) {
    const meta = card.querySelector('.edition-meta');
    const latest = card.querySelector('.edition-latest');
    if (!meta || !latest) return;
    if (!data) {
      meta.textContent = 'Could not check for stories just now';
      return;
    }
    const titles = headlines(data);
    const generated = generatedAt(data);
    const now = Date.now();
    meta.textContent = metaText(generated, titles.length, now);
    meta.classList.toggle('is-stale', generated > 0 && now - generated > STALE_MS);
    latest.replaceChildren(...titles.slice(0, LATEST_COUNT).map((title) => {
      const row = document.createElement('li');
      row.textContent = title;
      return row;
    }));
  }

  function init() {
    renderDateline();
    for (const card of document.querySelectorAll('.edition[data-edition]')) {
      fetchEdition(card.dataset.edition).then((data) => renderEdition(card, data));
    }
  }

  init();
})();
