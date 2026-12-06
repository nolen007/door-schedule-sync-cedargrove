// Forms with data-confirm="message" ask before they submit.
// Inputs with data-select select their text when clicked.
document.addEventListener('submit', function (event) {
  var form = event.target;
  if (form && form.hasAttribute && form.hasAttribute('data-confirm')) {
    if (!window.confirm(form.getAttribute('data-confirm'))) {
      event.preventDefault();
    }
  }
});

document.addEventListener('click', function (event) {
  var el = event.target;
  if (el && el.hasAttribute && el.hasAttribute('data-select') && typeof el.select === 'function') {
    el.select();
  }
});
