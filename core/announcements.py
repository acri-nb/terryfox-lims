"""The "What's new" banner shown at the top of every page.

To announce a new feature, edit ANNOUNCEMENT below and deploy. To stop
announcing, set it to None. Each announcement needs a new `id`: a person who
closed the previous banner has that id stored in their browser, and a new id
is what makes the next banner show again for them.

The banner also hides itself after `until`, so a forgotten announcement does
not stay on every page for good.
"""

import datetime

from django.utils import timezone

ANNOUNCEMENT = {
    'id': '2026-12-failed-flag',
    'until': datetime.date(2027, 1, 8),
    'title': 'New: flag a failed specimen',
    'text': (
        'On a case page, open "Flag a specimen as failed" under the specimens '
        'table to record why a specimen failed and what happens next. The '
        'case shows a FAILED tag, a comment is added automatically, and the '
        'case lists have a new "Failed specimen" filter.'
    ),
}


def current_announcement(today=None):
    """The announcement to show today, or None."""
    if not ANNOUNCEMENT:
        return None
    today = today or timezone.localdate()
    if today > ANNOUNCEMENT['until']:
        return None
    return ANNOUNCEMENT


def announcement(request):
    """Context processor: signed-in users only, the login page stays clean."""
    user = getattr(request, 'user', None)
    if not (user and user.is_authenticated):
        return {}
    return {'announcement': current_announcement()}
