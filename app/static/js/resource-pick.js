// Door page: keep the hidden resource name in step with the chosen calendar resource.
(function () {
  var sel = document.querySelector('select[name="resource_pick"]');
  var hid = document.getElementById('resource-name');
  if (!sel || !hid) return;
  function sync() {
    var o = sel.options[sel.selectedIndex];
    hid.value = (o && o.getAttribute('data-name')) || '';
  }
  sel.addEventListener('change', sync);
  sync();
})();
