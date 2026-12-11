# Backlog

Ideas that are not implemented yet, with where each one would plug in. Nothing here is a breaking change or blocks a release. Endpoint availability was checked against RomM 5.5.2 (`docs/openapi_5.5.2.json`).

## RomM 5.5

### Native save channels and snapshots

- **What:** RomM 5.5 syncs saves in channels (one playthrough of a game) that hold snapshots, with branches when two devices push to the same channel. Endpoints: `GET/POST /api/channels`, `PATCH/DELETE /api/channels/{id}`, `GET/POST /api/snapshots`, `PATCH /api/snapshots/{id}`, `GET /api/saves/layouts`.
- **Today:** Bifrost keeps using slots (`sync.slot`). `POST /api/saves` with a slot files the save as the next snapshot of the channel named after the slot, so uploads work, but conflicts, branches and pinning are invisible to Bifrost. **Observed 2026-12-11:** a save uploaded this way shows in the RomM web UI under the channel "default" with the label "legacy save" (Italian UI: "Client meno recente"). The UI shows that label for a save that has no snapshot, so uploads work but are not native snapshots. The claim above that the upload files the next snapshot was not true for this server (RomM 5.5.2); what decides the channel name was not checked.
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

## Dedicated console machine

Ideas for running Bifrost on a machine that is used as a living-room console, shared by several people. Nothing here is implemented. The pieces are ordered by dependency: each one is useful without the next.

### Multiple users (profiles)

- **Problem:** the config holds one `romm.client_token` and one `romm.device_id`, so whoever turns the machine on syncs as the configured user. Hooks, state (`~/.local/state/bifrost`) and cache (`~/.cache/bifrost`) are global too.
- **Profile:** a folder per user (`~/.config/bifrost/profiles/<name>/`) with its own token, `device_id`, state and cache. Paths, mappings and library settings stay shared. `bifrost profile use <name>` selects the active one; the config path is already a parameter of `load_config`.
- **Local saves are a cache of the active profile.** The pull before a game brings that user's saves into the shared emulator save folders and the push after it sends them back. Switching user forces a final push for the outgoing one.
- **Open policy (decide before coding):** what happens when the outgoing user still has a push pending (offline, weak network, power cut) and the next user's pull would overwrite the local copy. Options: refuse the switch until the push succeeds, or keep a per-profile queue of unsent saves aside. Bifrost's conflict handling does not cover this case today.
- **Shared files:** some emulators keep every game in one file or folder (PS2 memory cards). Per-user separation needs a per-profile path there, not only sync.
- **Per-user state:** favorites, play sessions and save states must not leak across profiles. Around 75 places outside `config.py` read the token or the device id, so the change touches many call sites.
- **Adding a user from the TV:** the device authorization flow (see above) with a QR code, instead of typing a pairing code.
- **Security:** one config file per profile with mode `600`, and an optional PIN if profiles must stay private from each other.

### Session layer: user picker, hotkeys, overlay

> Started: the GUI has a Users tile and a "Who's playing?" picker with each user's RomM picture. `bifrost session start [--with-power-off]` shows it before the frontend (exit 10 = Power off chosen). Still missing: installing it in the session script of a handheld/mini PC, repeating it after quit/resume/idle, and the QR enrolment screen.
>
> Done: `session start --then COMMAND` starts the frontend after the choice, and `session install-desktop` writes a desktop entry for it.

- **User picker before the frontend.** A small full-screen program, driven by the controller, runs from the session start script before ES-DE. There is no default user: the frontend starts only after a choice. It runs again after the frontend quits, after resume from suspend and after an idle timeout. This replaces an ES-DE custom system for switching, which is optional and so lets the default win.
- **Hotkey daemon.** Reads controllers from evdev independently of the emulator in front. A chord opens a menu of generic actions: close the game, pause and resume (`SIGSTOP`/`SIGCONT`), switch user (with the forced push), volume, system info.
- **Overlay menu.** An always-on-top window above the game. While it is open the daemon grabs the controller exclusively so the emulator sees no input.
- **Limits:** the menu of a standalone emulator (save states, settings, cheats) belongs to that emulator. The daemon can only send the emulator's own key combination, which is fragile and differs per emulator. A single rich menu for every system would need cores hosted inside the frontend, which is out of scope.
- **Measure first:** the frontend stays running behind the game and was seen using about 10-17% of one core. Check what it does while a game runs, with and without `SIGSTOP`, before deciding whether anything else is needed.

### Emulator setup and updates

- **Direct launch.** Let ES-DE launch emulators itself, through its own search rules for Flatpak and AppImage, instead of through the wrapper scripts of the emulator manager. Those wrappers update their backend and run its code at every game start. This step has almost no risk and is useful on its own. On the console machine only PCSX2 and RetroArch were already direct; the wrappers were still used for Dolphin, Cemu, BigPEmu, Model 2 and Xenia. Dolphin is converted, Cemu (Native) is planned next.
- **Declarative manifest.** For each emulator: how it is installed (Flatpak id or AppImage source), where it keeps saves and states, which systems it serves. `bifrost emulators install` and `bifrost emulators update`, with the same actions in the GUI. If every emulator has a Flatpak build, `flatpak update` is the only update mechanism needed. Check that each one exists and that the sandbox can reach the NAS mount.
- **Adopt, do not generate, emulator configuration.** Export the configuration of a working machine into a versioned folder and apply it on a new one, correcting only paths. Reproducing the per-emulator tuning (resolution, controllers, hotkeys, shaders) as templates is the expensive part and is not planned.
- **Native layout.** A second `LayoutProvider` next to the current one, so the existing layout keeps working for current users. Bifrost then defines where BIOS and saves go and tells the emulators.
- **Risks:** a new emulator version can change its configuration format and break a snapshot, so updates should be deliberate. Controller mappings and hotkeys need another owner once the manager is gone.

### Reproducible machine image

- **Idea:** describe the whole machine (OS, emulators, session layer, Bifrost, services, mounts) in a repository so it can be rebuilt, updated and rolled back as a unit, and so a wrong edit to the underlying OS cannot leave it unusable.
- **Why:** today a rebuild depends on notes and memory: emulator choices made in a setup tool and never written down, a package list reconstructed from shell history, manual Bluetooth pairing, and an unexplained filesystem dirty bit after shutdown. The machine is cheap and can fail; rebuilding it should be one command.
- **Todo (best cost and benefit, do these):**
  1. *Complete provisioning* (days): an idempotent install that covers every package, service, mount and configuration snapshot, plus the emulator manifest above. This gives most of the reproducibility. Risk: it relies on exported emulator configurations; if they are not catalogued, the rebuilt machine reproduces a partly unknown system, so list what each snapshot contains.
  2. *Rollback* (a day or two on top, stays on the current distribution): filesystem snapshots taken before updates with a boot entry to roll back, or a read-only root with a writable overlay and persistent data partitions. This gives the "cannot be broken" property without a new OS.
- **Optional, future:**
  3. *Image-based OS* (weeks): an image built from a repository by a pipeline, installed and upgraded atomically, or a declarative OS whose configuration is the system. Gives atomic updates and a byte-identical machine. Worth it only if a second identical machine is needed or the image is shared with others; for one machine the cost and benefit are weak.
     - *Container image on a Fedora-based immutable OS:* the most mature path. Needs a build pipeline, an update registry and signing; updates are hundreds of MB, also over WiFi; moving from the current distribution means a reinstall; debugging is slower because the system partition is read-only.
     - *Declarative OS (the repository is the system):* rollback by generation and builds on the device itself without a pipeline, but a steep learning curve, and emulators packaged as AppImage fit badly, so each emulator's package must be checked.
     - *Debian-based image:* maturity unknown; do not choose it without checking.
     - Include the WiFi chip firmware and driver in whatever image is built.
- **Status:** steps 1 and 2 are todo; step 3 is optional and depends on them, because an image needs the same manifest and configuration snapshots. Not verified: any of the image options on the target hardware, and download size over WiFi.

## Roadmap, by effort and benefit

Order proposed after comparing with other RomM clients and measuring a first run on the target machine. Efforts are estimates, not measurements. Items 1 to 4 are quick and partly produce the numbers needed to decide the rest.

| # | Item | Effort | Benefit | Notes |
|---|---|---|---|---|
| 1 | ~~Measure `with_rom_id_index` on the real RomM~~ **Done, no change needed** | Hours | None | Another RomM client measured listing by platform as 2-4 times slower with `with_rom_id_index=false` (RomM 5.1 alpha). Measured on RomM 5.5.2 (9,214 ROMs, 3 interleaved runs each, median): unscoped `limit=1000` about 900-1000 ms per page either way, and platform-scoped `limit=100` 90-185 ms either way, differences within noise. The value Bifrost sends is fine. A full unscoped page without files is about 18 MB (about 19 KB per ROM), so a full refresh of this library is roughly 170 MB; the delta fetch and the cache avoid it on normal runs. |
| 2 | Direct emulator launch, without the manager's wrapper scripts. **Partly done** (2026-12-11) | Hours to days | Medium to high | PCSX2 and RetroArch were already launched directly. Dolphin now has a direct find rule and the duplicate `n3ds` system that used `azahar.sh` was removed, on the console machine only (originals kept as `*.pre-direct-20261211-085649`); not yet tried with a game, because `gc`, `wii` and `n3ds` have none. **Later:** Cemu (Native), BigPEmu, Model 2 and Xenia still go through wrappers, and ShadPS4 and Ryujinx point to scripts that do not exist. Removes a network update and upstream code execution at every game start. Almost no risk. |
| 3 | Ethernet test and a real benchmark (save states, frame times, frontend cost) | Hours | Decides the rest | The frame-time overlay changes the machine, ask first. See "Measurements" below. |
| 4 | ~~CI check of every endpoint Bifrost uses against the stored OpenAPI files (5.1, 5.4, 5.5)~~ **Endpoints and model fields done** | 1-2 days | Medium, lasting | `tests/test_openapi_contract.py` reads the calls from `bifrost/api/client.py` and checks method and path in every spec; `.github/workflows/ci.yml` runs it. It also checks that every field of the client models in `bifrost/api/models.py` exists in the matching schema of each spec (`MODEL_SCHEMAS`). Query parameters are not checked yet. Add a new spec to `docs/` and to `SPECS` at each RomM release. |
| 5 | Complete idempotent provisioning (image step 1) | Days | High | Machine rebuilt with one command. Prerequisite for later items. |
| 6 | Rollback with snapshots (image step 2) | 1-2 days | High | "Cannot be broken" without changing OS. |
| 7 | ~~Small items from the lists above: `<sortname>`, `/simple` multi-disc lookup, now-playing heartbeat, sync sessions in `doctor`~~ **Done in PR #33** | Hours each | Low to medium | RomM drops a heartbeat after about 90 s, so a background keep-alive repeats it every 30 s during play. It shows on RomM's Activity page, not on the home page. |
| 8 | ~~Device authorization with QR~~ **Done in PR #34** | 2-3 days | Medium, enables 9 | `bifrost setup --device-auth`; QR needs the optional `segno` package. Setup and approval confirmed on a real RomM; a sync with the issued token and its scopes is still to check. |
| 9 | User profiles and the pending-save policy | 1-2 weeks | Highest | Fixes the shared-user problem. Decide the pending-save policy before coding. |
| 10 | User picker before the frontend | 3-5 days | High with 9 | Without it the default profile wins. |
| 11 | Emulator manifest, install and update, native layout | 1-2 weeks | Medium to high | Removes the dependency on the current emulator manager. The cost is the configuration snapshot. |
| 12 | Native save channels and snapshots | 2+ weeks | Medium | Changes the sync model. Other clients use it; do it after profiles. Slot uploads keep working meanwhile. |
| 13 | Hotkey daemon and overlay menu | 1-2 weeks | Medium | After 9 and 10, since switching user uses it. |
| 14 | Save-unit derivation for multi-file saves (GameCube, Switch, PS2 cards); favorites, collections and ratings toward RomM | Varies | Low to medium | Check first how much of favorites and collections Bifrost already handles. |
| 15 | Image-based OS | Weeks | Low for one machine | Optional, see above. |
| - | Custom frontend | Months | Negative | Ruled out by the data seen so far: the limit is emulation, not the frontend. |

Dependencies: 5 and 6 come before 15; 8 before 9; 9 and 10 before 13; 9 before 12; 2 before 11.

### Order from 2026-12-11, what is left

Items 7, 8 and 9 are done and 10 is mostly done (0.8.0). The rest, in the order proposed after that release:

1. **Close what is half done** (hours each, low risk):
   - 16. The `409 Slot has a newer save since your last sync` on a PS1 `.zip` save; cause not yet known, and it touches the core of the sync.
   - 17. ~~Measure the slow ES-DE start-up~~ **Done**: the hook costs about 0.3 s when nothing changed; the time is ES-DE parsing gamelists and loading the theme (see "ES-DE start-up looks slow" below). No change to the hook needed.
   - 18. ~~`session start --then COMMAND` and `session install-desktop`~~ **Done**: `--then` starts the frontend after the choice (also when no question is asked, never on Power off); `install-desktop` / `uninstall-desktop` write and remove a `.desktop` entry.
   - 19. Real-user tests of the save queue and the picker on the console machine, which needs a second user there (`profile add NAME --device-auth`).
   - 20. ~~Revoke a user's tokens on RomM when removing the profile~~ **Done**: `profile remove` sends the user's queued saves first, revokes the login (retried by later syncs when offline) and deletes the profile. The GUI can remove users too (Users, Manage users).
2. **Next, before item 3** (decided 2026-12-11): a GUI design system and an "Add user" flow.
   - Design system: a dark console look with a light retro-tech touch (cut corners, a thin stepped colour strip under the header, a pixel font only for the wordmark and captions, pixel icons). First slice done: tokens (`gui/theme.py`), pixel font and icons (`gui/pixel.py`), drawing helpers (`gui/widgets.py`), the new header, Home and the "Who's playing?" picker (users as cards, actions such as Power off as buttons of their own). To do: Settings, the action lists, the log view and tables (diagnostics as sections with status rows instead of command text, which needs structured output from `doctor`), the on-screen keyboard and dialogs; an indicator when more users than fit.
   - ~~Add user screen~~ **Done**: the profile is named after the RomM username (nothing to type on a controller); a QR drawn from the `segno` matrix with the code and address as fallback, then the profile and its picture. Removal of a user in the same Users management screen.
3. **Item 3**: Ethernet test and benchmark; they decide what follows.
3. **Item 2, the rest**: Cemu (Native), BigPEmu, Model 2 and Xenia still go through the manager's wrapper scripts.
4. **Item 11**: emulator manifest. Keep it generic, valid on any desktop, not tied to one machine.
5. **Items 5 and 6**: provisioning and rollback. Bifrost provides the manifest and install commands; rebuilding a particular machine stays outside Bifrost, in that machine's own configuration repository.
6. **Item 12**: native save channels and snapshots, once profiles and the picker have had real use.
7. **Item 13**: hotkey daemon and overlay.
8. **Items 14 and 15**: low priority.

Ideas noted, not scheduled: an optional PIN for the first (owner) user, asked before adding or removing users, changing the RomM server or switching back to the owner. It is family-level access control, not security.

## Measurements to take before deciding

On the target machine, with real gameplay, not menus:

Method: the user plays at the machine with the emulator's own on-screen display (speed, FPS, GPU) on, while a logger over SSH samples once a second (CPU per thread, GPU clock, temperature, bytes read from the NAS, WiFi retries). The file being tested is dropped from the NFS cache before each run. Machine: Intel N97 (4 cores), UHD iGPU (400-1200 MHz), ethernet 1 Gbit/s or WiFi 5 GHz, library on a NAS over NFS.

Results so far (2026-12-10/11):

- **Network is not the bottleneck.** Sequential NFS read: 37 MB/s over WiFi, 110 MB/s over ethernet. Random reads on a CHD: about 9-14 ms median on both links (ping under 1 ms), so that latency is the NAS disk. During PS2 play the read rate from the NAS stayed at or below 2.6 MB/s in every second (about 1,400 s of Final Fantasy X, including full-motion video, and several minutes of Tekken 5), about 14 times below what WiFi sustains. A WiFi run of real play was not done; only a short confirmation is left.
- **PS2 (PCSX2) is GPU-bound, not CPU- or network-bound.** CPU stayed at 15-27% on average and no emulator thread was saturated. The default upscaling of 3x (set by the emulator manager) is too heavy for this iGPU: speed was low. At 2x: Tekken 5 (fight) 56-60 FPS with the GPU reported above 99%; Final Fantasy X (explore, battle, video) full speed with the GPU clock mostly below 500 MHz. At native resolution: Tekken 5 a steady 60 FPS. The GPU percentage of the on-screen display read above 99% in all three Tekken runs, so it did not show headroom; the GPU clock in the log is the better signal. Per-game settings are the way to keep demanding games light while others get extra quality.
- **Bifrost hooks cost CPU at launch and exit.** One core at 100% for about 3 s when a game starts and again when it ends, then a second Python process for about 3 s after each. Not during play. Probably interpreter and import time on this CPU; worth measuring and trimming with lazy imports.
- **Saturn (RetroArch with a software core)**: in progress.

Still to do:

- **ES-DE start-up looks slow (reported 2026-12-11; measured the same day, the hook is not the cause).** ES-DE's own log on the desktop: 25 s and 40 s for two starts. About 7 s (warm disk cache) to 22 s (cold) go to parsing the 27 gamelists with 8,921 games, and about 17 s to loading the `iconic-es-de` theme at 2560x1440. The `startup` hook (`10-bifrost-sync.sh`) runs `timeout 15 bifrost sync --apply --incremental` in the foreground; with nothing new it takes 0.3 s (three runs, 0.26-0.29 s), so the hook adds under a second when the library is unchanged. Not measured: the hook while a delta has to be fetched (bounded by the 15 s timeout), and ES-DE with the hook disabled; both would only matter after a long offline period. Where the time goes is the size of the gamelists and the theme, not Bifrost; trying another theme or fewer systems on the home screen is the lever.
- N64 in game, Saturn in game, Xbox as an upper bound (expected CPU-bound: one core was pegged in a loading test).
- One short WiFi confirmation run (cable unplugged) for retries and jitter.
- Cost of the frontend process while a game runs, with and without pausing it.
- Frame times beyond the on-screen display (needs an overlay installed, which changes the machine, so ask first).
- Systems missing from the test library (GameCube, Wii, PSP, Dreamcast, 3DS) once games are added.
- Per-system recommended resolution and settings, to turn into configuration (see the emulator setup items above).

## Not planned

- `POST /api/sync/devices/{device_id}/push-pull`: a server-to-device trigger. Bifrost polls, so it would need a long-lived listener.
- Save and state visibility toggles (`/visibility`): sharing is out of scope for a device-sync tool.
