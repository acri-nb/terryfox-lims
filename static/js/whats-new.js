/* "What's new" banner: remember that it was closed.
 *
 * The banner carries data-announcement-id. Closing it stores that id in the
 * browser, and the next page hides a banner with the same id before anyone
 * sees it. A new announcement has a new id, so it shows again.
 *
 * Browser storage can be missing or blocked (private mode, strict settings):
 * then the banner simply shows on every page until its end date, which is
 * the same as having no script at all.
 */
(function () {
  var KEY = 'lims-dismissed-announcement';
  var banner = document.querySelector('[data-announcement-id]');
  if (!banner) return;
  var id = banner.getAttribute('data-announcement-id');

  try {
    if (window.localStorage.getItem(KEY) === id) {
      banner.remove();
      return;
    }
  } catch (e) {
    return;
  }

  var close = banner.querySelector('.btn-close');
  if (!close) return;
  close.addEventListener('click', function () {
    try { window.localStorage.setItem(KEY, id); } catch (e) { /* ignore */ }
  });
})();
