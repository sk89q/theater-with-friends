# Video settings

The admin changes the video settings on the Settings tab of `/manage` while the app runs.
Code: `theater/video_settings.py`; routes in `theater/manage.py`.

## What can be changed

| Key | Rule |
|---|---|
| `width`, `height` | even whole numbers, 160 to 3840 and 90 to 2160 |
| `preset` | `ultrafast`, `superfast`, `veryfast`, `faster`, `fast` or `medium` |
| `crf` | whole number, 14 to 35 |
| `maxrate`, `bufsize` | bitrate, 200k to 20000k |
| `max_download_height` | 360, 480, 720, 1080, 1440 or 2160 |

A change applies to the next item that starts encoding. The item on air is not touched.
`max_download_height` applies to downloads that have not started yet. A download that
has started keeps the height it began with.

## Defaults and overrides

The `THEATER_*` variables (`THEATER_WIDTH`, `THEATER_PRESET`, `THEATER_MAX_DOWNLOAD_HEIGHT`
and so on) are the defaults. Overrides saved by the admin win over them. Removing an override
(sending `null`, or Reset) returns that key to its default. An unusable environment value
falls back to a built-in value and logs a warning.

## Validation

`parse_value` checks every value and returns it in canonical form. Bitrates are accepted as
`<n>k` or `<n>M` (whole numbers) and stored as `<n>k`, so ffmpeg only sees `<n>k`. `bufsize`
must be at least `maxrate`; a save that breaks this is refused with an error naming both. A
save is all or nothing. Stored entries that are unknown, out of range or in conflict with the
defaults are kept in the file but ignored, and `inactive` in the API lists them with a reason.

## Storage

Overrides are in `<data_dir>/settings.json` (`THEATER_DATA_DIR`; `/data` in the image, the
`data` volume in Compose):

    {"version": 1, "values": {"width": 854, "height": 480}}

The login secret `session.key` is in the same directory. Saves write a temporary file, fsync it
and rename it over `settings.json`; leftover temporary files are deleted at startup.

- A file that is not valid JSON, not an object, has no usable version or has no `values`
  object is moved to `settings.json.bad` and the app starts with no overrides.
- A file with a newer `version`, or one that cannot be read, makes the store read-only: the
  file is left alone, its values are not applied, and saves fail with a message.
- If the data directory is not writable the app still starts; saving is disabled.

## API

All routes need the admin login. Writes must be JSON, same-site and small.

- `GET /manage/api/settings` returns `values` (in effect), `defaults`, `overridden`,
  `inactive`, `writable`, `unwritable_reason` and `fields` (type, range or choices, label).
- `POST /manage/api/settings` with `{"changes": {key: value, key: null}}` saves and returns
  the same object. Bad input is a 400; a store that cannot save is a 500 with a fixed message.
- `POST /manage/api/settings/reset` removes every override.

## Per-item snapshot

When an item starts, `Player` calls `store.overlay(settings)` once and gives that
snapshot to the encoder, so one item never mixes old and new values. Downloads take their own
snapshot when they start and record `download_height` on the item. The item records
`encoded_with` (`box`, `preset`, `crf`, `maxrate`, `bufsize`), which `/manage` shows in the
queue and history. The viewer API does not expose it.

## Back up, restore and reset

Use a POSIX shell (Git Bash needs `MSYS_NO_PATHCONV=1`). Back up while the app runs; the
file does not exist until something is saved:

    docker compose run --rm --no-deps -T theater tar czf - -C /data settings.json > settings.tgz

Restore and reset need the app stopped, because it keeps its own copy and its next save
would overwrite the file:

    docker compose stop theater
    docker compose run --rm --no-deps -T theater tar xzf - -C /data < settings.tgz
    docker compose run --rm --no-deps -T theater rm -f /data/settings.json   # reset
    docker compose start theater

`docker compose down -v` deletes the volume, including the settings and `session.key`.

## Tests

- `tests/test_video_settings.py`: parsing, defaults, file formats, read-only mode, saves.
- `tests/test_manage.py`, `tests/test_player.py`: the routes and the snapshots.
- `scripts/smoke.sh` (needs Docker) saves a setting, recreates the container and checks
  that the setting and the login cookie survive and that `/data` is the `data` volume.
