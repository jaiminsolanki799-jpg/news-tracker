/* Loaded as a blocking script in <head> so the saved theme is applied before first paint.
   It also owns the #theme button on every page, switches the web fonts on once they have
   arrived, and refuses to show the page inside another site's frame. */
(function () {
  'use strict';

  var STORAGE_KEY = 'nt:theme';
  var root = document.documentElement;
  var systemDark = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;

  function savedTheme() {
    try {
      var value = window.localStorage.getItem(STORAGE_KEY);
      return value === 'light' || value === 'dark' ? value : '';
    } catch (error) {
      return '';
    }
  }

  function currentTheme() {
    return root.getAttribute('data-theme') || (systemDark && systemDark.matches ? 'dark' : 'light');
  }

  function syncControls() {
    var dark = currentTheme() === 'dark';
    var button = document.getElementById('theme');
    if (button) {
      button.setAttribute('aria-pressed', String(dark));
      button.title = dark ? 'Switch to the day edition' : 'Switch to the night edition';
    }
    // Each edition has its own paper colour, so the browser chrome copies it from the page.
    var meta = document.querySelector('meta[name="theme-color"]');
    if (meta && document.body) {
      meta.setAttribute('content', window.getComputedStyle(document.body).backgroundColor);
    }
  }

  function toggleTheme() {
    var next = currentTheme() === 'dark' ? 'light' : 'dark';
    root.setAttribute('data-theme', next);
    try {
      window.localStorage.setItem(STORAGE_KEY, next);
    } catch (error) {
      // Storage is blocked (private mode): the choice lasts for this visit only.
    }
    syncAfterChange();
  }

  // With "reduce motion" switched on, the stylesheet turns every colour change into a
  // near-instant transition, so the paper colour is read again once that has finished.
  function syncAfterChange() {
    syncControls();
    window.setTimeout(syncControls, 80);
  }

  // This is a personal reading list, not something for another site to embed. Inside a frame
  // the page is hidden at once and replaced by one plain link that opens it properly.
  // app.js and home.js make the same check and do not start.
  function isFramed() {
    try {
      return window.top !== window.self;
    } catch (error) {
      return true;
    }
  }

  function showOnlyALink() {
    var link = document.createElement('a');
    link.className = 'framed-link';
    link.href = window.location.href;
    link.target = '_top';
    link.textContent = 'Open the News Desk';
    document.body.replaceChildren(link);
    root.style.removeProperty('display');
  }

  // The Google Fonts stylesheet is marked media="print" in the page, so a font host that is
  // slow to answer cannot hold up the first paint. It is switched on here once it has
  // arrived; until then, and when it never arrives, the fallback fonts are used.
  function useWebFonts() {
    var fonts = document.querySelector('link[data-fonts]');
    if (!fonts) return;
    var switchOn = function () {
      fonts.media = 'all';
    };
    if (fonts.sheet) switchOn();
    else fonts.addEventListener('load', switchOn);
  }

  var initial = savedTheme();
  if (initial) root.setAttribute('data-theme', initial);

  if (isFramed()) {
    root.style.setProperty('display', 'none');
    document.addEventListener('DOMContentLoaded', showOnlyALink);
    return;
  }

  useWebFonts();
  document.addEventListener('DOMContentLoaded', function () {
    var button = document.getElementById('theme');
    if (button) button.addEventListener('click', toggleTheme);
    syncControls();
  });
  if (systemDark && systemDark.addEventListener) systemDark.addEventListener('change', syncAfterChange);
})();
