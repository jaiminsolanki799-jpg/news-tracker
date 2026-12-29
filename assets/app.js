/* Dashboard logic shared by et-prime/ and website-news/. Plain browser JavaScript,
   no dependencies and no build step. Everything read from data/<key>.json is treated
   as untrusted: text only ever reaches the page through textContent, and links only
   after safeUrl(). */
(function () {
  'use strict';

  // ---------- Settings ----------

  const PAGE_SIZE = 30;
  const DEFAULT_RANGE = '3';
  const DAY_MS = 24 * 60 * 60 * 1000;
  const STALE_MS = 3 * 60 * 60 * 1000;
  const REFETCH_MS = 5 * 60 * 1000;
  const TICK_MS = 60 * 1000;
  const READ_CAP = 2000;
  const VALUATION_MIN_SCORE = 2;
  const LEAD_SUMMARY_CHARS = 170;
  const SEARCH_DELAY_MS = 180;
  const TOAST_MS = 3200;
  const TOP_BUTTON_AFTER_PX = 700;
  const URL_LIMIT = 1800;
  const MIN_TITLE_IN_URL = 80;

  const GEMINI_API = 'https://generativelanguage.googleapis.com/v1beta/models/';
  const GEMINI_MODELS = ['gemini-flash-latest', 'gemini-2.5-flash'];
  const GEMINI_TIMEOUT_MS = 60 * 1000;
  const GEMINI_APP = 'https://gemini.google.com/app';
  // Apps that accept a prefilled question in the address. Gemini does not.
  const PREFILL_URLS = {
    claude: 'https://claude.ai/new?q=',
    chatgpt: 'https://chatgpt.com/?q=',
    perplexity: 'https://www.perplexity.ai/search?q='
  };
  const APPS = ['claude', 'chatgpt', 'perplexity', 'gemini'];

  const CAVEAT = 'If you cannot open the link, say so and work only from the headline and summary above. '
    + 'Flag anything uncertain instead of guessing, and do not invent numbers.';
  const TASKS = {
    summary: {
      ask: 'Summarise this news story in plain English.',
      want: 'Give me the story in three short bullet points, then one line on why it matters and one line on who is affected.'
    },
    valuation: {
      ask: 'Look at this news story the way a valuation analyst in India would.',
      want: 'Cover what happened and the figures actually reported (price, stake, valuation, multiples), the likely effect '
        + 'on value for the company and its peers, and any regulatory angle (SEBI, RBI, MCA, IBC, tax). '
        + 'Keep reported facts and your own estimates clearly apart.'
    },
    research: {
      ask: 'Research this news story in more depth.',
      want: 'Give the background, what other reliable sources report, the key numbers and where each comes from, '
        + 'what is still unknown and what to watch next. Link to your sources.'
    }
  };

  // Plain words for the fetcher's valuation signals; an unknown signal shows under its own name.
  const SIGNAL_REASONS = {
    'M&A': 'a deal or stake sale',
    Valuation: 'a stated valuation',
    Funding: 'a fundraise',
    IPO: 'a listing',
    'Buyback & payout': 'a buyback or payout',
    Results: 'company results',
    'Rates & macro': 'rates or the wider economy',
    Distress: 'financial distress',
    Ratings: 'a rating action',
    Rules: 'a rule change',
    'PE / VC': 'private equity or venture money'
  };

  const RANGE_NOTES = {
    1: 'in the last 24 hours',
    3: 'in the last 3 days',
    7: 'in the last 7 days',
    all: 'in the archive'
  };

  const FOCUSABLE = 'a[href], button, input, select, summary';

  const KEY = document.body.dataset.dashboard || '';
  const READ_KEY = `nt:${KEY}:read`;
  const SAVED_KEY = `nt:${KEY}:saved`;
  const APP_KEY = 'nt:aiApp';
  const GEMINI_KEY = 'nt:geminiKey';

  const $ = (id) => document.getElementById(id);
  const dom = {
    page: document.querySelector('main'),
    dateline: $('dateline'),
    refresh: $('refresh'),
    updated: $('updated'),
    chipsGroup: $('chips-group'),
    q: $('q'),
    filterCount: $('filter-count'),
    range: $('range'),
    unread: $('unread'),
    markAll: $('mark-all'),
    clearFilters: $('clear-filters'),
    chipsCategory: $('chips-category'),
    chipsTopic: $('chips-topic'),
    chipsSource: $('chips-source'),
    count: $('count'),
    list: $('list'),
    more: $('more'),
    bars: $('bars'),
    status: $('status'),
    top: $('top'),
    toast: $('toast'),
    aiBackdrop: $('ai-backdrop'),
    aiSheet: $('ai-sheet'),
    aiClose: $('ai-close'),
    aiStory: $('ai-story'),
    aiTasks: $('ai-tasks'),
    aiGrid: $('ai-grid'),
    aiApp: $('ai-app'),
    aiPrompt: $('ai-prompt'),
    aiKeyWrap: $('ai-key-wrap'),
    aiKey: $('ai-key'),
    aiKeySave: $('ai-key-save'),
    aiKeyClear: $('ai-key-clear'),
    aiRun: $('ai-run'),
    aiAnswer: $('ai-answer'),
    aiShare: $('ai-share'),
    aiCopy: $('ai-copy')
  };

  const state = {
    data: blankData(),
    loaded: false,
    loading: false,
    lastAttempt: 0,
    // Why the list is empty when it is not the filters' doing: { title, text, retry }.
    problem: { title: 'Loading the stories', text: '', retry: false },
    view: 'all',
    range: DEFAULT_RANGE,
    unreadOnly: false,
    facets: { category: new Set(), topic: new Set(), source: new Set() },
    terms: [],
    shown: PAGE_SIZE,
    listed: [],
    open: new Set(),
    read: new Set(),
    saved: new Map(),
    aiApp: 'claude',
    geminiKey: '',
    sheet: { item: null, task: 'summary', opener: null, request: null }
  };

  const FACETS = [
    { kind: 'category', box: dom.chipsCategory, valuesOf: (item) => (item.category ? [item.category] : []), order: () => [] },
    { kind: 'topic', box: dom.chipsTopic, valuesOf: (item) => item.topics, order: () => state.data.topics },
    {
      kind: 'source',
      box: dom.chipsSource,
      valuesOf: (item) => (item.source ? [item.source] : []),
      order: () => state.data.sources.map((source) => source.name)
    }
  ];

  const cardItems = new WeakMap();
  let nextUid = 1;
  let toastTimer = 0;
  let searchTimer = 0;

  // ---------- Small helpers ----------

  // A lone surrogate (legal in JSON) would make encodeURIComponent throw later on.
  const SURROGATES = /[\uD800-\uDBFF][\uDC00-\uDFFF]|[\uD800-\uDFFF]/g;

  function str(value) {
    if (typeof value !== 'string') return '';
    return value.replace(SURROGATES, (match) => (match.length === 2 ? match : '')).trim();
  }

  function strings(value) {
    return Array.isArray(value) ? Array.from(new Set(value.map(str).filter(Boolean))) : [];
  }

  function count(value) {
    return Number.isInteger(value) && value > 0 ? value : 0;
  }

  function timestamp(value) {
    const ms = typeof value === 'string' ? Date.parse(value) : NaN;
    return Number.isFinite(ms) && ms > 0 ? ms : 0;
  }

  function plural(number, one, many) {
    return `${number} ${number === 1 ? one : many}`;
  }

  function stories(number) {
    return plural(number, 'story', 'stories');
  }

  function clip(text, limit) {
    if (text.length <= limit) return text;
    let cut = text.slice(0, limit);
    const space = cut.lastIndexOf(' ');
    if (space > limit * 0.6) cut = cut.slice(0, space);
    // Never end on the first half of an emoji.
    cut = cut.replace(/[\uD800-\uDBFF]$/, '');
    return `${cut.replace(/[\s.,;:]+$/, '')}…`;
  }

  function safeUrl(value) {
    if (typeof value !== 'string' || !/^https?:\/\//i.test(value.trim())) return '';
    try {
      const url = new URL(value.trim());
      return url.protocol === 'http:' || url.protocol === 'https:' ? url.href : '';
    } catch (error) {
      return '';
    }
  }

  function hostOf(url) {
    try {
      return new URL(url).hostname.replace(/^www\./, '');
    } catch (error) {
      return url;
    }
  }

  function el(tag, attrs, ...children) {
    const node = document.createElement(tag);
    for (const [name, value] of Object.entries(attrs || {})) {
      if (value === false || value === null || value === undefined) continue;
      if (name === 'text') node.textContent = value;
      else node.setAttribute(name, value === true ? '' : value);
    }
    for (const child of children) {
      if (child) node.append(child);
    }
    return node;
  }

  function setText(node, text) {
    if (node.textContent !== text) node.textContent = text;
  }

  function ago(then, now, compact) {
    const minutes = Math.floor((now - then) / 60000);
    if (minutes < 1) return 'just now';
    if (minutes < 60) return compact ? `${minutes}m ago` : `${minutes} min ago`;
    const hours = Math.floor(minutes / 60);
    if (hours < 24) return compact ? `${hours}h ago` : `${plural(hours, 'hour', 'hours')} ago`;
    const days = Math.floor(hours / 24);
    return compact ? `${days}d ago` : `${plural(days, 'day', 'days')} ago`;
  }

  // Assembled from parts so the wording does not change with the browser's locale data.
  function dateParts(date, options) {
    const parts = {};
    for (const part of new Intl.DateTimeFormat('en-GB', options).formatToParts(date)) parts[part.type] = part.value;
    return parts;
  }

  function exactDate(ms) {
    const part = dateParts(new Date(ms), {
      weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', hour: 'numeric', minute: '2-digit', hour12: true
    });
    return `${part.weekday} ${part.day} ${part.month} ${part.year}, ${part.hour}:${part.minute} ${part.dayPeriod}`;
  }

  const store = {
    read(name) {
      try {
        return window.localStorage.getItem(name);
      } catch (error) {
        return null;
      }
    },
    readJson(name) {
      try {
        return JSON.parse(this.read(name));
      } catch (error) {
        return null;
      }
    },
    write(name, value) {
      try {
        window.localStorage.setItem(name, value);
        return true;
      } catch (error) {
        return false;
      }
    },
    remove(name) {
      try {
        window.localStorage.removeItem(name);
      } catch (error) {
        // Storage is blocked, so there was nothing to remove.
      }
    }
  };

  // ---------- Data ----------

  function blankData() {
    return { generatedAt: 0, retentionDays: 10, groups: [], topics: [], sources: [], items: [], byId: new Map() };
  }

  function normaliseItem(raw) {
    if (!raw || typeof raw !== 'object') return null;
    const link = safeUrl(raw.link);
    const title = str(raw.title) || link;
    const id = str(raw.id) || link || title;
    if (!title) return null;
    const published = timestamp(raw.published);
    const item = {
      id,
      uid: nextUid++,
      title,
      link,
      summary: str(raw.summary),
      source: str(raw.source),
      group: str(raw.group),
      category: str(raw.category),
      publisher: str(raw.publisher),
      published: published || timestamp(raw.first_seen),
      dateKnown: raw.date_known === true && published > 0,
      topics: strings(raw.topics),
      score: count(raw.val_score),
      signals: strings(raw.val_signals)
    };
    item.haystack = [item.title, item.summary, item.source, item.publisher, item.group, item.category]
      .concat(item.topics).join(' ').toLowerCase();
    return item;
  }

  function normaliseSource(raw) {
    const source = raw && typeof raw === 'object' ? raw : {};
    return {
      name: str(source.name) || 'Unnamed source',
      ok: source.ok === true,
      fetched: count(source.fetched),
      kept: count(source.kept),
      error: str(source.error)
    };
  }

  function normaliseData(raw) {
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return null;
    const data = blankData();
    data.generatedAt = timestamp(raw.generated_at);
    data.retentionDays = count(raw.retention_days) || data.retentionDays;
    data.groups = strings(raw.groups);
    data.topics = strings(raw.topics);
    data.sources = (Array.isArray(raw.sources) ? raw.sources : []).map(normaliseSource);
    for (const rawItem of Array.isArray(raw.items) ? raw.items : []) {
      const item = normaliseItem(rawItem);
      if (!item || data.byId.has(item.id)) continue;
      data.byId.set(item.id, item);
      data.items.push(item);
      if (item.group && !data.groups.includes(item.group)) data.groups.push(item.group);
    }
    data.items.sort((a, b) => b.published - a.published || (a.id < b.id ? -1 : 1));
    return data;
  }

  // The contract shape again, so a saved story can be read back by normaliseItem().
  function snapshot(item, savedAt) {
    return {
      id: item.id,
      title: item.title,
      link: item.link,
      summary: item.summary,
      source: item.source,
      group: item.group,
      category: item.category || null,
      publisher: item.publisher || null,
      published: item.published ? new Date(item.published).toISOString() : null,
      date_known: item.dateKnown,
      topics: item.topics,
      val_score: item.score,
      val_signals: item.signals,
      saved_at: new Date(savedAt).toISOString()
    };
  }

  // ---------- Stored preferences ----------

  function loadPrefs() {
    const read = store.readJson(READ_KEY);
    if (Array.isArray(read)) state.read = new Set(read.filter((id) => typeof id === 'string'));
    const saved = store.readJson(SAVED_KEY);
    for (const raw of Array.isArray(saved) ? saved : []) {
      const item = normaliseItem(raw);
      if (item) state.saved.set(item.id, { item, savedAt: timestamp(raw.saved_at) || Date.now() });
    }
    const app = store.read(APP_KEY);
    if (APPS.includes(app)) state.aiApp = app;
    state.geminiKey = str(store.read(GEMINI_KEY));
  }

  function persistRead() {
    const ids = Array.from(state.read).slice(-READ_CAP);
    state.read = new Set(ids);
    store.write(READ_KEY, JSON.stringify(ids));
  }

  function persistSaved() {
    const rows = Array.from(state.saved.values(), (entry) => snapshot(entry.item, entry.savedAt));
    return store.write(SAVED_KEY, JSON.stringify(rows));
  }

  // ---------- Which stories are showing ----------

  function inRange(item, now) {
    return state.range === 'all' || now - item.published <= Number(state.range) * DAY_MS;
  }

  function matchesFacets(item) {
    return FACETS.every((facet) => {
      const wanted = state.facets[facet.kind];
      return !wanted.size || facet.valuesOf(item).some((value) => wanted.has(value));
    });
  }

  function matchesQuery(item) {
    return state.terms.every((term) => item.haystack.includes(term));
  }

  function savedItems() {
    return Array.from(state.saved.values())
      .sort((a, b) => b.savedAt - a.savedAt)
      .map((entry) => state.data.byId.get(entry.item.id) || entry.item);
  }

  function itemsFor(view) {
    if (view === 'saved') return savedItems();
    if (view === 'valuation') {
      return state.data.items
        .filter((item) => item.score >= VALUATION_MIN_SCORE)
        .sort((a, b) => b.score - a.score || b.published - a.published);
    }
    if (view.startsWith('group:')) return state.data.items.filter((item) => item.group === view.slice(6));
    return state.data.items;
  }

  function visibleItems(view) {
    const now = Date.now();
    return itemsFor(view).filter((item) => (view === 'saved' || inRange(item, now))
      && (!state.unreadOnly || !state.read.has(item.id))
      && matchesFacets(item)
      && matchesQuery(item));
  }

  function activeFilterCount() {
    const chips = FACETS.reduce((sum, facet) => sum + state.facets[facet.kind].size, 0);
    return chips + (state.range === DEFAULT_RANGE ? 0 : 1) + (state.unreadOnly ? 1 : 0);
  }

  function facetOptions(facet) {
    const present = new Set(state.facets[facet.kind]);
    for (const item of state.data.items) {
      for (const value of facet.valuesOf(item)) present.add(value);
    }
    const preferred = facet.order().filter((value) => present.has(value));
    const others = Array.from(present).filter((value) => !preferred.includes(value)).sort((a, b) => a.localeCompare(b));
    return preferred.concat(others);
  }

  // ---------- Rendering: header, sections and filters ----------

  function renderDateline() {
    const part = dateParts(new Date(), { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' });
    setText(dom.dateline, `${part.weekday}, ${part.day} ${part.month} ${part.year}`);
  }

  function renderUpdated(announce) {
    const generated = state.data.generatedAt;
    const now = Date.now();
    const stale = generated > 0 && now - generated > STALE_MS;
    let text = '';
    if (stale) text = `Last updated ${ago(generated, now)}. The automatic refresh may have stopped.`;
    else if (generated) text = `Updated ${ago(generated, now)} · refreshes about every 30 minutes`;
    // A screen reader should hear a real refresh, not the once-a-minute change of "12 min ago".
    dom.updated.setAttribute('aria-live', announce ? 'polite' : 'off');
    dom.updated.classList.toggle('is-stale', stale);
    setText(dom.updated, text);
  }

  function buildChip(spec) {
    return el('button', { type: 'button', class: 'chip', 'data-key': spec.key, 'aria-pressed': String(spec.on) },
      spec.label,
      spec.count === undefined ? null : ' ',
      spec.count === undefined ? null : el('span', { class: 'chip-count', text: String(spec.count) }));
  }

  // Rebuilding a chip row must not throw away the reader's place in it.
  function renderChips(box, specs) {
    const focusedKey = box.contains(document.activeElement) ? document.activeElement.dataset.key : undefined;
    const scrolled = box.scrollLeft;
    box.replaceChildren(...specs.map(buildChip));
    box.scrollLeft = scrolled;
    if (focusedKey === undefined) return;
    const again = Array.from(box.children).find((chip) => chip.dataset.key === focusedKey);
    if (again) again.focus({ preventScroll: true });
  }

  function renderSections() {
    const groups = state.data.groups.map((group) => {
      const key = `group:${group}`;
      return { key, label: group, count: visibleItems(key).length, on: state.view === key };
    });
    renderChips(dom.chipsGroup, [
      { key: 'all', label: 'All', on: state.view === 'all' },
      { key: 'valuation', label: '★ Valuation desk', on: state.view === 'valuation' },
      { key: 'saved', label: `★ Saved (${state.saved.size})`, on: state.view === 'saved' }
    ].concat(groups));
  }

  function renderFilters() {
    for (const button of dom.range.querySelectorAll('[data-range]')) {
      button.setAttribute('aria-pressed', String(button.dataset.range === state.range));
    }
    dom.unread.checked = state.unreadOnly;
    const active = activeFilterCount();
    setText(dom.filterCount, active ? String(active) : '');
    for (const facet of FACETS) {
      const options = facetOptions(facet);
      const wanted = state.facets[facet.kind];
      facet.box.closest('.filter-row').hidden = options.length === 0;
      renderChips(facet.box, options.map((value) => ({ key: value, label: value, on: wanted.has(value) })));
    }
  }

  function renderCount() {
    const total = state.listed.length;
    if (!total) {
      setText(dom.count, state.problem && state.view !== 'saved' ? '' : 'No stories');
      return;
    }
    const unread = state.listed.filter((item) => !state.read.has(item.id)).length;
    const noun = state.view === 'saved' ? plural(total, 'saved story', 'saved stories') : stories(total);
    setText(dom.count, `${noun} · ${unread} unread`);
  }

  // ---------- Rendering: story cards ----------

  function kickerParts(item) {
    const section = item.category || item.group || item.source;
    const origin = item.publisher || (item.category ? item.group : '');
    return { section, origin: origin.toLowerCase() === section.toLowerCase() ? '' : origin };
  }

  function buildTime(item) {
    if (!item.published) return null;
    return el('time', {
      class: 'kicker-time',
      datetime: new Date(item.published).toISOString(),
      'data-ts': String(item.published),
      text: ago(item.published, Date.now(), true)
    });
  }

  function buildKicker(item) {
    const parts = kickerParts(item);
    const saved = state.saved.has(item.id);
    return el('div', { class: 'kicker' },
      el('span', { class: 'kicker-text' },
        parts.section && el('span', { class: 'kicker-section', text: parts.section }),
        parts.origin && el('span', { class: 'kicker-source', text: parts.origin }),
        buildTime(item)),
      el('button', {
        type: 'button', class: 'save', 'data-act': 'save', 'aria-pressed': String(saved), 'aria-label': 'Save this story',
        text: saved ? '★' : '☆'
      }));
  }

  function buildPills(className, label, values) {
    if (!values.length) return null;
    const itemClass = className === 'tags' ? 'tag' : 'badge';
    return el('ul', { class: className, 'aria-label': label },
      ...values.map((value) => el('li', { class: itemClass, text: value })));
  }

  function listWords(words) {
    return words.length > 1 ? `${words.slice(0, -1).join(', ')} and ${words[words.length - 1]}` : words.join('');
  }

  function whyText(item) {
    if (!item.signals.length) return `it scores ${item.score} on the valuation keywords.`;
    const reasons = item.signals.map((signal) => SIGNAL_REASONS[signal] || signal);
    return `the headline points to ${listWords(reasons)} (score ${item.score}).`;
  }

  function dateLine(item) {
    const from = item.source ? ` · from ${item.source}` : '';
    if (!item.published) return `Date unknown${from}`;
    const when = exactDate(item.published);
    return item.dateKnown ? `Published ${when}${from}` : `First seen ${when} · date estimated${from}`;
  }

  function buildDetail(item, id, open, withBadges) {
    return el('div', { class: 'detail', id, hidden: !open },
      item.summary && el('p', { class: 'detail-summary', text: item.summary }),
      el('p', { class: 'detail-date', text: dateLine(item) }),
      buildPills('tags', 'Topics', item.topics),
      withBadges && buildPills('badges', 'Valuation signals', item.signals));
  }

  function buildActions(item) {
    const button = (act, label) => el('button', { type: 'button', class: 'action', 'data-act': act, text: label });
    return el('div', { class: 'actions' },
      item.link && el('a', {
        class: 'action action-read', 'data-act': 'read', href: item.link, target: '_blank', rel: 'noopener noreferrer',
        'aria-label': 'Read the original article (opens in a new tab)', text: 'Read ↗\uFE0E'
      }),
      button('summarise', 'Summarise'),
      button('ask', 'Ask AI'),
      button('share', 'Share'));
  }

  function buildCard(item, isLead) {
    const open = state.open.has(item.id);
    const onDesk = state.view === 'valuation';
    const detailId = `detail-${item.uid}`;
    const classes = ['story', isLead && 'lead', open && 'is-open', state.read.has(item.id) && 'is-read'];
    const card = el('article', { class: classes.filter(Boolean).join(' '), 'data-id': item.id },
      buildKicker(item),
      el('h2', { class: 'headline' },
        el('button', {
          type: 'button', class: 'headline-btn', 'data-act': 'toggle', 'aria-expanded': String(open),
          'aria-controls': detailId, text: item.title
        })),
      item.summary && el('p', { class: 'summary', text: isLead ? clip(item.summary, LEAD_SUMMARY_CHARS) : item.summary }),
      onDesk && buildPills('badges', 'Valuation signals', item.signals),
      onDesk && el('p', { class: 'why' }, el('span', { class: 'why-label', text: 'Why it is here: ' }), whyText(item)),
      buildActions(item),
      buildDetail(item, detailId, open, !onDesk));
    cardItems.set(card, item);
    return card;
  }

  function buildNotice(title, text, actions) {
    return el('div', { class: 'notice' },
      el('p', { class: 'notice-title', text: title }),
      text && el('p', { class: 'notice-text', text }),
      actions.length > 0 && el('div', { class: 'notice-actions' },
        ...actions.map(([act, label]) => el('button', { type: 'button', class: 'btn', 'data-act': act, text: label }))));
  }

  function emptyNotice() {
    if (state.view !== 'saved' && state.problem) {
      return buildNotice(state.problem.title, state.problem.text, state.problem.retry ? [['retry', 'Try again']] : []);
    }
    const narrowed = activeFilterCount() > 0 || state.terms.length > 0;
    if (state.view === 'saved' && !state.saved.size) {
      return buildNotice('Nothing saved yet',
        `Tap the ☆ on a story to keep it here. Saved stories stay even after they leave the ${state.data.retentionDays}-day archive.`, []);
    }
    const actions = [];
    if (state.view !== 'saved' && state.range !== 'all') actions.push(['all-dates', 'Show all dates']);
    if (narrowed) actions.push(['clear', 'Clear search and filters']);
    const title = state.view === 'valuation' ? 'No valuation stories here' : 'No stories match';
    return buildNotice(title, 'Try a wider date range, or clear the search and filters.', actions);
  }

  function appendCards(from) {
    const until = Math.min(state.shown, state.listed.length);
    const hasLead = state.view === 'all' && state.terms.length === 0;
    const cards = state.listed.slice(from, until).map((item, offset) => buildCard(item, hasLead && from + offset === 0));
    dom.list.append(...cards);
    return cards[0];
  }

  function renderMore() {
    const left = state.listed.length - Math.min(state.shown, state.listed.length);
    dom.more.hidden = left <= 0;
    setText(dom.more, `Show ${Math.min(PAGE_SIZE, left)} more · ${left} left`);
  }

  function renderList() {
    state.listed = visibleItems(state.view);
    dom.list.replaceChildren();
    if (state.listed.length) appendCards(0);
    else dom.list.append(emptyNotice());
    renderMore();
    renderCount();
  }

  function refreshTimes() {
    const now = Date.now();
    for (const node of dom.list.querySelectorAll('time[data-ts]')) {
      setText(node, ago(Number(node.dataset.ts), now, true));
    }
  }

  // ---------- Rendering: panels ----------

  function tally(items, valuesOf, order) {
    const counts = new Map();
    for (const item of items) {
      for (const value of valuesOf(item)) counts.set(value, (counts.get(value) || 0) + 1);
    }
    const names = order.filter((name) => counts.has(name));
    for (const name of counts.keys()) {
      if (!names.includes(name)) names.push(name);
    }
    return names.map((name) => [name, counts.get(name)]);
  }

  function buildBarGroup(title, rows) {
    if (!rows.length) return null;
    const most = Math.max(...rows.map((row) => row[1]));
    return el('div', { class: 'bar-group' },
      el('p', { class: 'bar-heading', text: title }),
      ...rows.map(([name, value]) => {
        const fill = el('span', { class: 'bar-fill' });
        fill.style.setProperty('--bar', `${Math.round((value / most) * 100)}%`);
        return el('div', { class: 'bar-row' },
          el('span', { class: 'bar-label', text: name }),
          el('span', { class: 'bar-track' }, fill),
          el('span', { class: 'bar-value', text: String(value) }));
      }));
  }

  function renderBars() {
    const now = Date.now();
    const items = state.data.items.filter((item) => inRange(item, now));
    dom.bars.closest('.panel').hidden = state.data.items.length === 0;
    dom.bars.replaceChildren(...[
      el('p', { class: 'panel-note', text: `${stories(items.length)} ${RANGE_NOTES[state.range]}` }),
      buildBarGroup('By source', tally(items, (item) => (item.group ? [item.group] : []), state.data.groups)),
      buildBarGroup('By topic', tally(items, (item) => item.topics, state.data.topics))
    ].filter(Boolean));
  }

  function buildStatusRow(source) {
    const detail = `${source.fetched} fetched · ${source.kept} kept${source.error ? ` · ${source.error}` : ''}`;
    return el('li', { class: `status-row ${source.ok ? 'is-ok' : 'is-failed'}` },
      el('span', { class: 'status-name', text: source.name }),
      el('span', { class: 'status-state', text: source.ok ? 'OK' : 'Failed' }),
      el('span', { class: 'status-detail', text: detail }));
  }

  function renderStatus() {
    const sources = state.data.sources;
    const failed = sources.filter((source) => !source.ok).length;
    const note = failed
      ? `${failed} of ${plural(sources.length, 'source', 'sources')} failed at the last refresh.`
      : `All ${plural(sources.length, 'source', 'sources')} worked at the last refresh.`;
    dom.status.closest('.panel').hidden = sources.length === 0;
    dom.status.closest('.panels').hidden = sources.length === 0 && state.data.items.length === 0;
    dom.status.replaceChildren(
      el('p', { class: 'panel-note', text: note }),
      el('ul', { class: 'status-list' }, ...sources.map(buildStatusRow)));
  }

  function renderAll(announce) {
    renderDateline();
    renderUpdated(announce);
    renderSections();
    renderFilters();
    renderList();
    renderBars();
    renderStatus();
  }

  // ---------- Small page furniture ----------

  function toast(message) {
    window.clearTimeout(toastTimer);
    dom.toast.textContent = message;
    dom.toast.classList.add('is-on');
    toastTimer = window.setTimeout(() => dom.toast.classList.remove('is-on'), TOAST_MS);
  }

  function copyWithSelection(text) {
    const active = document.activeElement;
    const box = el('textarea', { class: 'visually-hidden', readonly: true, 'aria-hidden': 'true' });
    box.value = text;
    document.body.append(box);
    box.select();
    let copied = false;
    try {
      copied = document.execCommand('copy');
    } catch (error) {
      copied = false;
    }
    box.remove();
    if (active instanceof HTMLElement) active.focus({ preventScroll: true });
    return copied;
  }

  async function copyText(text) {
    try {
      await navigator.clipboard.writeText(text);
      return true;
    } catch (error) {
      return copyWithSelection(text);
    }
  }

  async function shareOrCopy(payload, text, copiedMessage) {
    if (navigator.share) {
      try {
        await navigator.share(payload);
        return;
      } catch (error) {
        // The reader closed the share sheet: that is not a failure.
        if (error && error.name === 'AbortError') return;
      }
    }
    toast((await copyText(text)) ? copiedMessage : 'Could not copy. Your browser blocked it.');
  }

  function onScroll() {
    const far = window.scrollY > TOP_BUTTON_AFTER_PX;
    if (dom.top.hidden === far) dom.top.hidden = !far;
  }

  function scrollToTop() {
    const calm = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    window.scrollTo({ top: 0, behavior: calm ? 'auto' : 'smooth' });
  }

  // After a change of section the new list should start under the sticky bar, not mid-way down.
  function scrollToStories() {
    const barHeight = dom.chipsGroup.parentElement.getBoundingClientRect().height;
    const offset = dom.page.getBoundingClientRect().top - barHeight;
    if (offset < 0) window.scrollBy(0, offset);
  }

  function revealChip(box, key) {
    const chip = Array.from(box.children).find((node) => node.dataset.key === key);
    if (!chip) return;
    const boxRect = box.getBoundingClientRect();
    const chipRect = chip.getBoundingClientRect();
    box.scrollLeft += chipRect.left - boxRect.left - (boxRect.width - chipRect.width) / 2;
  }

  // ---------- Filter and view changes ----------

  function applyFilters() {
    state.shown = PAGE_SIZE;
    renderSections();
    renderFilters();
    renderList();
    renderBars();
  }

  function setView(view) {
    state.view = view;
    state.shown = PAGE_SIZE;
    renderSections();
    renderList();
    revealChip(dom.chipsGroup, view);
    scrollToStories();
  }

  function setRange(range) {
    state.range = range;
    applyFilters();
  }

  function toggleFacet(kind, value) {
    const wanted = state.facets[kind];
    if (wanted.has(value)) wanted.delete(value);
    else wanted.add(value);
    applyFilters();
  }

  function clearFilters() {
    state.range = DEFAULT_RANGE;
    state.unreadOnly = false;
    state.terms = [];
    dom.q.value = '';
    for (const facet of FACETS) state.facets[facet.kind].clear();
    applyFilters();
  }

  function onSearchInput() {
    window.clearTimeout(searchTimer);
    searchTimer = window.setTimeout(() => {
      state.terms = dom.q.value.toLowerCase().split(/\s+/).filter(Boolean);
      applyFilters();
    }, SEARCH_DELAY_MS);
  }

  function showMore() {
    const from = state.shown;
    state.shown += PAGE_SIZE;
    const first = appendCards(from);
    renderMore();
    if (first) first.querySelector('.headline-btn').focus({ preventScroll: true });
  }

  // ---------- Story actions ----------

  function markRead(item, card) {
    if (state.read.has(item.id)) return;
    state.read.add(item.id);
    persistRead();
    card.classList.add('is-read');
    renderCount();
  }

  function markAllRead() {
    const unread = state.listed.filter((item) => !state.read.has(item.id));
    if (!unread.length) {
      toast('Everything here is already read');
      return;
    }
    for (const item of unread) state.read.add(item.id);
    persistRead();
    renderSections();
    renderList();
    toast(`Marked ${stories(unread.length)} as read`);
  }

  function toggleDetail(item, card, control) {
    const open = !state.open.has(item.id);
    if (open) state.open.add(item.id);
    else state.open.delete(item.id);
    card.classList.toggle('is-open', open);
    control.setAttribute('aria-expanded', String(open));
    card.querySelector('.detail').hidden = !open;
    if (open) markRead(item, card);
  }

  function toggleSave(item, card, control) {
    const saving = !state.saved.has(item.id);
    if (saving) state.saved.set(item.id, { item, savedAt: Date.now() });
    else state.saved.delete(item.id);
    const kept = persistSaved();
    control.setAttribute('aria-pressed', String(saving));
    control.textContent = saving ? '★' : '☆';
    renderSections();
    if (!saving) toast('Removed from Saved');
    else toast(kept ? 'Saved' : 'Saved for this visit only. This browser is not storing data.');
  }

  function shareStory(item) {
    shareOrCopy({ title: item.title, url: item.link }, item.link || item.title, 'Link copied');
  }

  const CARD_ACTIONS = {
    toggle: toggleDetail,
    save: toggleSave,
    read: markRead,
    share: shareStory,
    summarise: (item) => openAssistant(state.aiApp, 'summary', item),
    ask: (item, card, control) => openSheet(item, control)
  };

  const NOTICE_ACTIONS = {
    retry: () => load('manual'),
    clear: clearFilters,
    'all-dates': () => setRange('all')
  };

  function onListClick(event) {
    const control = event.target.closest('[data-act]');
    if (!control) return;
    const act = control.dataset.act;
    const card = control.closest('.story');
    const item = card && cardItems.get(card);
    if (item && CARD_ACTIONS[act]) CARD_ACTIONS[act](item, card, control);
    else if (!card && NOTICE_ACTIONS[act]) NOTICE_ACTIONS[act]();
  }

  function onChipClick(event, handler) {
    const chip = event.target.closest('.chip');
    if (chip) handler(chip.dataset.key);
  }

  // ---------- Ask AI: prompts and links ----------

  function buildPrompt(task, item, titleLimit, summaryLimit) {
    const lines = [TASKS[task].ask, '', `Headline: ${clip(item.title, titleLimit)}`];
    const origin = item.publisher || item.source || item.group;
    if (origin) lines.push(`Source: ${origin}`);
    if (item.link) lines.push(`Link: ${item.link}`);
    if (item.summary && summaryLimit > 0) lines.push(`Summary from the feed: ${clip(item.summary, summaryLimit)}`);
    lines.push('', TASKS[task].want, CAVEAT);
    return lines.join('\n');
  }

  function fullPrompt(task, item) {
    return buildPrompt(task, item, Infinity, Infinity);
  }

  // Chat apps cut off or reject very long addresses, so the summary gives way first and
  // then, for an unusually long headline, the end of the headline.
  function promptUrl(base, task, item) {
    const address = (titleLimit, summaryLimit) => base + encodeURIComponent(buildPrompt(task, item, titleLimit, summaryLimit));
    let titleLimit = item.title.length;
    let summaryLimit = item.summary.length;
    while (summaryLimit > 0 && address(titleLimit, summaryLimit).length > URL_LIMIT) summaryLimit = Math.max(0, summaryLimit - 40);
    while (titleLimit > MIN_TITLE_IN_URL && address(titleLimit, summaryLimit).length > URL_LIMIT) titleLimit -= 20;
    return address(titleLimit, summaryLimit);
  }

  async function copyForGemini(task, item) {
    const copied = await copyText(fullPrompt(task, item));
    toast(copied ? 'Prompt copied. Paste it in Gemini.' : 'Could not copy the prompt. Open Ask AI and use Copy.');
  }

  function openAssistant(app, task, item) {
    if (PREFILL_URLS[app]) {
      window.open(promptUrl(PREFILL_URLS[app], task, item), '_blank', 'noopener,noreferrer');
      return;
    }
    copyForGemini(task, item);
    window.open(GEMINI_APP, '_blank', 'noopener,noreferrer');
  }

  // ---------- Ask AI: the sheet ----------

  function renderSheet() {
    const { item, task } = state.sheet;
    for (const button of dom.aiTasks.querySelectorAll('[data-task]')) {
      button.setAttribute('aria-pressed', String(button.dataset.task === task));
    }
    dom.aiPrompt.textContent = fullPrompt(task, item);
    for (const link of dom.aiGrid.querySelectorAll('[data-app]')) {
      const base = PREFILL_URLS[link.dataset.app];
      if (base) link.href = promptUrl(base, task, item);
    }
  }

  function renderKey() {
    dom.aiKeyWrap.classList.toggle('has-key', Boolean(state.geminiKey));
  }

  function lockScroll(locked) {
    const root = document.documentElement;
    // On a desktop the scrollbar disappears with the lock; pad the page so it does not jump sideways.
    const scrollbar = window.innerWidth - root.clientWidth;
    root.classList.toggle('is-sheet-open', locked);
    document.body.style.setProperty('padding-right', locked && scrollbar > 0 ? `${scrollbar}px` : '');
  }

  function openSheet(item, opener) {
    state.sheet.item = item;
    state.sheet.task = 'summary';
    state.sheet.opener = opener;
    dom.aiStory.textContent = item.title;
    dom.aiAnswer.replaceChildren();
    renderSheet();
    dom.aiBackdrop.hidden = false;
    dom.aiSheet.hidden = false;
    lockScroll(true);
    dom.aiSheet.scrollTop = 0;
    dom.aiSheet.focus({ preventScroll: true });
  }

  function returnFocus() {
    const { item, opener } = state.sheet;
    if (opener && opener.isConnected) {
      opener.focus({ preventScroll: true });
      return;
    }
    // The list was redrawn while the sheet was open, so find the same story's button again.
    const card = Array.from(dom.list.children).find((node) => cardItems.get(node) && cardItems.get(node).id === item.id);
    const button = card && card.querySelector('[data-act="ask"]');
    if (button) button.focus({ preventScroll: true });
  }

  function closeSheet() {
    if (dom.aiSheet.hidden) return;
    cancelGemini();
    dom.aiSheet.hidden = true;
    dom.aiBackdrop.hidden = true;
    lockScroll(false);
    returnFocus();
    state.sheet.item = null;
    state.sheet.opener = null;
  }

  function setTask(task) {
    if (!TASKS[task] || task === state.sheet.task) return;
    cancelGemini();
    state.sheet.task = task;
    dom.aiAnswer.replaceChildren();
    renderSheet();
  }

  function onSheetKeydown(event) {
    if (dom.aiSheet.hidden) return;
    if (event.key === 'Escape') {
      event.preventDefault();
      closeSheet();
      return;
    }
    if (event.key !== 'Tab') return;
    const stops = Array.from(dom.aiSheet.querySelectorAll(FOCUSABLE)).filter((node) => node.getClientRects().length > 0);
    const first = stops[0];
    const last = stops[stops.length - 1];
    const active = document.activeElement;
    const leavingStart = event.shiftKey && (active === first || active === dom.aiSheet);
    const leavingEnd = !event.shiftKey && active === last;
    if (leavingStart || leavingEnd || !dom.aiSheet.contains(active)) {
      event.preventDefault();
      (leavingStart ? last : first).focus();
    }
  }

  function onAssistantClick(event) {
    const link = event.target.closest('[data-app]');
    // The Gemini link opens the app by itself; the prompt travels on the clipboard.
    if (link && link.dataset.app === 'gemini') copyForGemini(state.sheet.task, state.sheet.item);
  }

  function setPreferredApp() {
    if (!APPS.includes(dom.aiApp.value)) return;
    state.aiApp = dom.aiApp.value;
    store.write(APP_KEY, state.aiApp);
  }

  function sharePrompt() {
    const { item, task } = state.sheet;
    const prompt = fullPrompt(task, item);
    shareOrCopy({ title: item.title, text: prompt }, prompt, 'Prompt copied');
  }

  async function copyPrompt() {
    const copied = await copyText(fullPrompt(state.sheet.task, state.sheet.item));
    toast(copied ? 'Prompt copied' : 'Could not copy. Open “See the question” and copy it by hand.');
  }

  // ---------- Ask AI: answer on this page with the reader's own Gemini key ----------

  function saveKey() {
    const key = dom.aiKey.value.trim();
    // An API key is plain printable ASCII; anything else cannot be sent as a header.
    if (!/^[\x21-\x7E]{10,}$/.test(key)) {
      toast(key ? 'That does not look like an API key' : 'Paste your Gemini API key first');
      dom.aiKey.focus();
      return false;
    }
    state.geminiKey = key;
    const kept = store.write(GEMINI_KEY, key);
    dom.aiKey.value = '';
    renderKey();
    toast(kept ? 'Key saved in this browser' : 'Key kept for this visit only. This browser is not storing data.');
    return true;
  }

  function clearKey() {
    cancelGemini();
    state.geminiKey = '';
    store.remove(GEMINI_KEY);
    renderKey();
    dom.aiKey.focus();
    toast('Key removed');
  }

  function showAnswerNote(text, isError) {
    dom.aiAnswer.replaceChildren(el('p', { class: isError ? 'answer-note is-error' : 'answer-note', text }));
  }

  function setRunBusy(busy) {
    dom.aiRun.setAttribute('aria-busy', String(busy));
    setText(dom.aiRun, busy ? 'Asking Gemini' : 'Answer here with Gemini');
  }

  function cancelGemini() {
    const request = state.sheet.request;
    if (!request) return;
    state.sheet.request = null;
    request.controller.abort();
    setRunBusy(false);
  }

  function geminiError(status) {
    if (status === 400 || status === 401 || status === 403) {
      return 'Google did not accept this API key. Check that it was copied in full and that the Gemini API is switched on for it.';
    }
    if (status === 429) {
      return 'This key has used up its quota for now. Wait a little and try again, or open the story in one of the apps above.';
    }
    if (status >= 500) return `Gemini is having trouble right now (error ${status}). Try again in a minute.`;
    return `Gemini could not answer (error ${status}).`;
  }

  function groundingSources(candidate) {
    const meta = candidate.groundingMetadata;
    const chunks = meta && Array.isArray(meta.groundingChunks) ? meta.groundingChunks : [];
    const byUrl = new Map();
    for (const chunk of chunks) {
      const web = chunk && typeof chunk.web === 'object' && chunk.web ? chunk.web : {};
      const url = safeUrl(web.uri);
      if (url && !byUrl.has(url)) byUrl.set(url, str(web.title) || hostOf(url));
    }
    return Array.from(byUrl, ([url, title]) => ({ url, title }));
  }

  function parseGemini(payload) {
    const candidates = payload && Array.isArray(payload.candidates) ? payload.candidates : [];
    const candidate = candidates[0] && typeof candidates[0] === 'object' ? candidates[0] : {};
    const parts = candidate.content && Array.isArray(candidate.content.parts) ? candidate.content.parts : [];
    const text = parts.map((part) => (part && typeof part.text === 'string' ? part.text : '')).join('').trim();
    if (!text) return { error: 'Gemini sent back no answer for this story. Try again, or open it in one of the apps above.' };
    return { text, sources: groundingSources(candidate) };
  }

  async function askGemini(prompt, grounded, request) {
    const body = { contents: [{ parts: [{ text: prompt }] }] };
    if (grounded) body.tools = [{ google_search: {} }];
    try {
      for (const model of GEMINI_MODELS) {
        const response = await fetch(`${GEMINI_API}${model}:generateContent`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json', 'x-goog-api-key': state.geminiKey },
          body: JSON.stringify(body),
          signal: request.controller.signal
        });
        // 404 means this model name has been retired: try the next one.
        if (response.status === 404) continue;
        if (!response.ok) return { error: geminiError(response.status) };
        return parseGemini(await response.json());
      }
      return { error: 'Google no longer offers the Gemini models this page knows. Use one of the apps above instead.' };
    } catch (error) {
      if (request.timedOut) return { error: 'Gemini took longer than a minute, so the request was stopped. Try again.' };
      if (error instanceof SyntaxError) return { error: 'Gemini sent back something this page could not read. Try again.' };
      return { error: 'Could not reach Google. Check your internet connection and try again.' };
    }
  }

  async function runGemini() {
    if (state.sheet.request) return;
    if (!state.geminiKey && !saveKey()) return;
    const { item, task } = state.sheet;
    const request = { controller: new AbortController(), timedOut: false };
    state.sheet.request = request;
    const timer = window.setTimeout(() => {
      request.timedOut = true;
      request.controller.abort();
    }, GEMINI_TIMEOUT_MS);
    setRunBusy(true);
    showAnswerNote('Asking Gemini. This can take up to a minute.', false);
    const result = await askGemini(fullPrompt(task, item), task === 'research', request);
    window.clearTimeout(timer);
    // The sheet was closed or the question changed while waiting: drop this answer.
    if (state.sheet.request !== request) return;
    state.sheet.request = null;
    setRunBusy(false);
    if (result.error) showAnswerNote(result.error, true);
    else renderAnswer(result);
  }

  // ---------- Ask AI: a small markdown renderer that builds DOM nodes, never HTML ----------

  // A link target may hold one level of brackets, as in ".../wiki/Example_(company)".
  const INLINE = /\*\*(?=\S)(.+?)\*\*|\*(?=[^\s*])([^*]+?)\*|\[([^\]]+)\]\(((?:[^()\s]|\([^()\s]*\))+)\)|(https?:\/\/[^\s<>"'`]+)/;

  function answerLink(href, label) {
    const url = safeUrl(href);
    return url ? el('a', { href: url, target: '_blank', rel: 'noopener noreferrer', text: label }) : el('span', { text: label });
  }

  function inlineNode(match, token) {
    if (match[1]) return el('strong', null, inline(match[1]));
    if (match[2]) return el('em', null, inline(match[2]));
    if (match[3]) return answerLink(match[4], match[3]);
    return answerLink(token, token);
  }

  function inline(text) {
    const out = document.createDocumentFragment();
    let rest = text;
    for (let match = INLINE.exec(rest); match; match = INLINE.exec(rest)) {
      // A bare address should not swallow the full stop or bracket that follows it.
      const token = match[5] ? match[5].replace(/[.,;:!?)\]]+$/, '') : match[0];
      out.append(rest.slice(0, match.index), inlineNode(match, token));
      rest = rest.slice(match.index + token.length);
    }
    out.append(rest);
    return out;
  }

  function parseLine(line) {
    const bullet = /^[-*•]\s+(.+)$/.exec(line);
    if (bullet) return { kind: 'ul', text: bullet[1] };
    const numbered = /^(\d{1,3})[.)]\s+(.+)$/.exec(line);
    if (numbered) return { kind: 'ol', text: numbered[2], value: numbered[1] };
    const heading = /^(#{1,6})\s+(.+)$/.exec(line);
    if (heading) return { kind: heading[1].length <= 2 ? 'h3' : 'h4', text: heading[2] };
    if (!line || /^([-*_])\1{2,}$/.test(line)) return { kind: 'break' };
    return { kind: 'text', text: line };
  }

  function renderMarkdown(source) {
    const out = document.createDocumentFragment();
    let paragraph = [];
    let list = null;
    const endParagraph = () => {
      if (paragraph.length) out.append(el('p', null, inline(paragraph.join(' '))));
      paragraph = [];
    };
    for (const rawLine of source.split(/\r?\n/)) {
      const line = parseLine(rawLine.trim());
      if (line.kind === 'text') {
        list = null;
        paragraph.push(line.text);
        continue;
      }
      endParagraph();
      if (line.kind === 'ul' || line.kind === 'ol') {
        if (!list || list.localName !== line.kind) {
          list = el(line.kind);
          out.append(list);
        }
        list.append(el('li', { value: line.value }, inline(line.text)));
      } else if (line.kind !== 'break') {
        // A blank line keeps a list going (answers often space their points out); a heading ends it.
        list = null;
        out.append(el(line.kind, null, inline(line.text)));
      }
    }
    endParagraph();
    return out;
  }

  function renderAnswer(result) {
    const sources = result.sources.length > 0 && el('div', { class: 'answer-sources' },
      el('p', { class: 'sheet-label', text: 'Sources Gemini used' }),
      el('ol', null, ...result.sources.map((source) => el('li', null, answerLink(source.url, source.title)))));
    dom.aiAnswer.replaceChildren(...[
      el('div', { class: 'md' }, renderMarkdown(result.text)),
      sources,
      el('p', { class: 'answer-caution', text: 'AI answers can be wrong. Check the original article before relying on this.' })
    ].filter(Boolean));
  }

  // ---------- Loading ----------

  function problemFor(kind, status) {
    if (kind === 'network') {
      return { title: 'Could not load the stories', text: 'Check your internet connection, then try again.', retry: true };
    }
    if (kind === 'http') {
      return {
        title: 'The stories are not available right now',
        text: `The story file could not be opened (error ${status}). It may not be published yet. Try again in a few minutes.`,
        retry: true
      };
    }
    if (kind === 'json') {
      return {
        title: 'The story file could not be read',
        text: 'It looks damaged. It should repair itself at the next automatic refresh, in about half an hour.',
        retry: true
      };
    }
    if (kind === 'not-yet') {
      return {
        title: 'No stories yet',
        text: 'The first automatic refresh has not run. Check back in a little while.',
        retry: false
      };
    }
    return { title: 'No stories in the archive', text: 'The last refresh found nothing to show. Check back later.', retry: false };
  }

  async function fetchData() {
    let response;
    try {
      response = await fetch(`../data/${encodeURIComponent(KEY)}.json?t=${Date.now()}`, { cache: 'no-store' });
    } catch (error) {
      return { problem: problemFor('network') };
    }
    if (!response.ok) return { problem: problemFor('http', response.status) };
    try {
      const data = normaliseData(await response.json());
      return data ? { data } : { problem: problemFor('json') };
    } catch (error) {
      return { problem: problemFor('json') };
    }
  }

  function acceptData(data, mode) {
    const fresh = state.loaded ? data.items.filter((item) => !state.data.byId.has(item.id)).length : 0;
    state.data = data;
    state.loaded = true;
    state.problem = null;
    if (!data.items.length) state.problem = problemFor(data.generatedAt ? 'empty' : 'not-yet');
    if (state.view.startsWith('group:') && !data.groups.includes(state.view.slice(6))) state.view = 'all';
    renderAll(true);
    if (fresh) toast(plural(fresh, 'new story', 'new stories'));
    else if (mode === 'manual') toast('Up to date');
  }

  function rejectLoad(problem, mode) {
    if (state.loaded) {
      if (mode === 'manual') toast('Could not refresh. Showing the stories loaded earlier.');
      return;
    }
    state.problem = problem;
    renderAll(true);
  }

  function setLoading(loading) {
    state.loading = loading;
    dom.refresh.classList.toggle('is-busy', loading);
    dom.refresh.setAttribute('aria-busy', String(loading));
  }

  async function load(mode) {
    if (state.loading) return;
    setLoading(true);
    const result = await fetchData();
    state.lastAttempt = Date.now();
    setLoading(false);
    if (result.data) acceptData(result.data, mode);
    else rejectLoad(result.problem, mode);
  }

  function reloadIfDue() {
    if (document.visibilityState === 'visible' && Date.now() - state.lastAttempt > REFETCH_MS) load('auto');
  }

  function tick() {
    renderDateline();
    renderUpdated(false);
    refreshTimes();
  }

  // ---------- Start ----------

  function bindFilters() {
    dom.chipsGroup.addEventListener('click', (event) => onChipClick(event, setView));
    for (const facet of FACETS) {
      facet.box.addEventListener('click', (event) => onChipClick(event, (value) => toggleFacet(facet.kind, value)));
    }
    dom.range.addEventListener('click', (event) => {
      const button = event.target.closest('[data-range]');
      if (button) setRange(button.dataset.range);
    });
    dom.unread.addEventListener('change', () => {
      state.unreadOnly = dom.unread.checked;
      applyFilters();
    });
    dom.markAll.addEventListener('click', markAllRead);
    dom.clearFilters.addEventListener('click', clearFilters);
    dom.q.addEventListener('input', onSearchInput);
  }

  function bindSheet() {
    dom.aiClose.addEventListener('click', closeSheet);
    dom.aiBackdrop.addEventListener('click', closeSheet);
    document.addEventListener('keydown', onSheetKeydown);
    dom.aiTasks.addEventListener('click', (event) => {
      const button = event.target.closest('[data-task]');
      if (button) setTask(button.dataset.task);
    });
    dom.aiGrid.addEventListener('click', onAssistantClick);
    dom.aiApp.addEventListener('change', setPreferredApp);
    dom.aiShare.addEventListener('click', sharePrompt);
    dom.aiCopy.addEventListener('click', copyPrompt);
    dom.aiKeySave.addEventListener('click', saveKey);
    dom.aiKeyClear.addEventListener('click', clearKey);
    dom.aiKey.addEventListener('keydown', (event) => {
      if (event.key === 'Enter') saveKey();
    });
    dom.aiRun.addEventListener('click', runGemini);
  }

  function bindPage() {
    dom.list.addEventListener('click', onListClick);
    dom.more.addEventListener('click', showMore);
    dom.refresh.addEventListener('click', () => load('manual'));
    dom.top.addEventListener('click', scrollToTop);
    window.addEventListener('scroll', onScroll, { passive: true });
    document.addEventListener('visibilitychange', reloadIfDue);
    window.addEventListener('pageshow', reloadIfDue);
    window.setInterval(tick, TICK_MS);
  }

  function init() {
    loadPrefs();
    dom.aiApp.value = state.aiApp;
    renderKey();
    renderAll(false);
    bindFilters();
    bindSheet();
    bindPage();
    load('first');
  }

  init();
})();
