"""Activities a person uploads themselves, for whoever has no Garmin account.

A FIT, GPX or TCX file from any watch or app, or a whole Strava export. There is nothing
to sync: each upload is stored once, and lands in the same tables a Garmin activity does.
"""

SOURCE = "file"
# The one payload an upload leaves: what its detail screen draws.
PAGE = "activity_file"
