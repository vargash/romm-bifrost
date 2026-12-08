# Backlog

Ideas that are not implemented yet, with where each one would plug in. Nothing here is a breaking change or blocks a release. Endpoint availability was checked against RomM 5.5.2 (`docs/openapi_5.5.2.json`).

## RomM 5.5

### Native save channels and snapshots

- **What:** RomM 5.5 syncs saves in channels (one playthrough of a game) that hold snapshots, with branches when two devices push to the same channel. Endpoints: `GET/POST /api/channels`, `PATCH/DELETE /api/channels/{id}`, `GET/POST /api/snapshots`, `PATCH /api/snapshots/{id}`, `GET /api/saves/layouts`.
- **Today:** Bifrost keeps using slots (`sync.slot`). `POST /api/saves` with a slot files the save as the next snapshot of the channel named after the slot, so uploads work, but conflicts, branches and pinning are invisible to Bifrost.
- **Effort and impact:** large, changes the sync model; only worth it if branch handling or pinning from the device matters.

## Ideas from the old `feature/romm-5.0-api-alignment` branch

That branch (11 commits from July 2026, last commit `0b3dbf1`, never reviewed through a PR) cannot be rebased onto the current code, but these ideas are not in `main` yet.

### Realtime "now playing" heartbeat

- `POST /api/activity/heartbeat` on the ES-DE `game-start` hook and `DELETE` on `game-end`/quit/poweroff/suspend, so the RomM UI shows what is being played. Resolve the `rom_id` with the same ROM index save sync builds. Fail open: errors are logged and never block a launch or a sync.
- Today play time only reaches RomM later, through the play sessions flushed at save-sync completion.

### `<sortname>` in gamelists

- Write `<sortname>` from `gamelist_metadata.sort_name` so ES-DE can use RomM's sort order. `gamelist.py` already lists `gamelist_metadata` among its metadata sources but does not write a sort name.

### Lighter ROM lookup for multi-disc folders

- `multidisc.py` calls `GET /api/roms/{id}` per folder ROM only to read `files`. `GET /api/roms/{id}/simple` skips the saves, states and screenshots joins and is cheaper on large libraries.

### Device authorization flow

- `POST /api/auth/device/init` and `/api/auth/device/token` (with `approve` and `deny` on the RomM side) give a token with limited scopes, as an alternative to the pairing-code exchange `bifrost setup` uses now.

## Smaller API additions

- **`GET /api/saves/identifiers`**: lists every save id for the user, as `/api/roms/identifiers` does for ROMs. A cheap existence check before a full `list_saves()`; low impact because save libraries are small.
- **`GET /api/sync/sessions`** (and `/{session_id}`): server-side sync history. `SyncSessionSchema` already exists in `bifrost/api/models.py` but is unused. `bifrost doctor` could show the last sync of this device.

## Not planned

- `POST /api/sync/devices/{device_id}/push-pull`: a server-to-device trigger. Bifrost polls, so it would need a long-lived listener.
- Save and state visibility toggles (`/visibility`): sharing is out of scope for a device-sync tool.
