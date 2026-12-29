/* Loaded as a blocking script in <head> so the saved theme is applied before first paint.
   It also owns the #theme button on every page. */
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

  var initial = savedTheme();
  if (initial) root.setAttribute('data-theme', initial);

  document.addEventListener('DOMContentLoaded', function () {
    var button = document.getElementById('theme');
    if (button) button.addEventListener('click', toggleTheme);
    syncControls();
  });
  if (systemDark && systemDark.addEventListener) systemDark.addEventListener('change', syncAfterChange);
})();
