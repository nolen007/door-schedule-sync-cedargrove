// Time zone field: hint at the browser's zone, and use it when the app is still on UTC.
(function () {
  var sel = document.getElementById('tz-select');
  var hint = document.getElementById('tz-hint');
  if (!sel || !hint) return;
  var browserTz = (Intl.DateTimeFormat().resolvedOptions() || {}).timeZone;
  if (!browserTz || browserTz === sel.value) return;
  var exists = Array.prototype.some.call(sel.options, function (o) { return o.value === browserTz; });
  if (!exists) return;
  if (sel.dataset.current === 'UTC') { sel.value = browserTz; }
  hint.hidden = false;
  hint.textContent = 'Your browser is set to ' + browserTz + '.';
})();
