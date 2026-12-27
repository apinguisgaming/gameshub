# GameHub improvement checklist

Start here when continuing the refactor. Check off work after verification and add the evidence to the log below. Leave partially completed work open.

## 1. Baseline and safeguards

- [x] Record the clean starting revision and run the existing tests in a disposable copy.
- [x] Restore Geo Bingo test collection and update the location endpoint tests.
- [x] Check Battleship sonar rejection before a shot, energy use and private results after a shot.
- [x] Provide a disposable SQLite test runner that excludes local service credentials. See [running tests](README.md#running-the-automated-test-suite).
- [x] Capture registered URLs, aliases, asset locations, portal links and save IDs before reorganizing packages.
- [x] Cover all five games for creation, capacity, repeated joins, spectators, host transfer, departures, reconnects and empty rooms. Test heartbeat timeout, recovery and eviction separately.
- [x] Exercise concurrent moves, stale writes, unauthorized moves, repeated result submissions, private data and restarts. Track the failures below.
- [ ] Verify actual browser reconnects and live event delivery after network loss. Local tests capture outgoing payloads synchronously.
- [x] Verify backup and restore on disposable data before any storage migration.

## 2. Portal

- [x] Separate portal grouping from technical game type. Keep online games and local Impostor together.
- [x] Group cards under Multiplayer, Singleplayer and Musik & Tools. Preserve custom cards and responsive grids.
- [x] Label local play and improve Song Guesser description contrast.
- [ ] Verify desktop and phone layouts, login, hover, keyboard focus, long titles and each card destination in a browser.
- [x] Generate standard online card badges from the manifest player limits. Keep local play labels and custom cards intact.
- [ ] Revisit favorites, recent games, resume, active rooms, search and global room-code entry as the library grows.

## 3. Shared multiplayer engine

Every move, including a game-specific ability, goes through the engine. A game validates its rules and returns state changes, events and any outcome. The engine owns persistence, authorization, synchronization and recovery.

- [x] Capture the departing role and original roster before removal. Test forfeits in Connect Four and Battleship, including loss attribution.
- [x] Deduplicate returning spectators in both Song Guesser and Geo Bingo.
- [x] Share duel membership, action dispatch, version checks, transactional win/loss recording and public updates. Reject stale moves with HTTP 409.
- [ ] Centralize room creation, invitations, joining, repeat joins, spectator promotion, kicking, capacity, host transfer and cleanup.
- [ ] Distinguish deliberate departure from temporary disconnect. Add configurable grace periods and departure policies.
- [ ] Standardize action inputs, errors, membership, host, spectator, phase and turn permissions.
- [ ] Use version-checked writes for every room mutation. Re-evaluate conflicts safely and publish only committed state.
- [ ] Record wins, losses, draws, scores and match history once per match, including retries.
- [ ] Require explicit public data and authorized per-player views. Cover snapshots, deltas, action responses and custom events.
- [ ] Version live updates, recover missed or reordered events and test synchronization across workers.
- [ ] Share ready checks, settings, start, finish, rematch and return-to-lobby behavior.
- [ ] Extract optional duel, turn, round, simultaneous submission, deadline, team, voting and chat features as games need them.

## 4. Browser client and shared interface

- [x] Connect Four and Battleship share version-aware room watching, Pusher recovery, heartbeat, polling fallback, cleanup, room lists and invite-link copying.
- [x] Verify stale updates, missed deltas, HTTP 409 recovery, late responses, polling intervals and lobby visibility with simulated events.
- [x] Move Song Guesser to shared versioned snapshots, presence, heartbeat and polling recovery.
- [x] Move Geo Bingo to the shared client with member-specific HTTP views and version-only room notifications.
- [x] Move Secret Hitler to the shared client for state, private views, presence, heartbeat, reconnects and cleanup. Derive announcements from committed room changes.
- [ ] Consolidate Pusher subscriptions, presence, cleanup, heartbeat, reconnect, full refresh, delta handling and custom events.
- [x] Measure idle requests, background tabs, redundant writes and worker behavior before tuning intervals.
- [ ] Share themed room browser, creation, settings, invitation, lobby, player list and spectator components.
- [ ] Share game header, connection status, timer, confirmations, notifications, results, rematch and optional chat.

## 5. Game migrations, one at a time

For each migration, compare existing behavior and verify two clients, a spectator, reconnects, end-of-match results and private views where relevant.

- [x] Connect Four and Battleship use the shared duel engine for joins, actions, forfeits and results. See the [duel guide](README.md#adding-a-two-player-game).
- [ ] Verify rematch and lobby controls in both browsers and assess which turn rules can be shared.
- [ ] Battleship. Cover placement, fleet visibility, reconnects, commander abilities and separate board rendering.
- [x] Song Guesser. Deduplicate spectators and guesses, synchronize playback and rounds, and handle simultaneous answers through the [round engine](README.md#adding-a-simultaneous-round-game).
- [ ] Song Guesser. Separate the song library and verify playback with deployed audio and live Pusher.
- [x] Geo Bingo. Share round persistence, expiration, private proofs, concurrent submissions, judging, chat and results. Restore the review camera on reconnect.
- [ ] Geo Bingo. Verify two browsers with live Maps and Pusher, measure Maps requests and review geographical caching.
- [x] Secret Hitler. Separate phases, role permissions, voting, legislation, executive powers and special events. Check simultaneous ballots and results.
- [ ] Verify Secret Hitler on a live five-player room with presence, reconnects, simultaneous votes and a rematch.

## 6. Organization and developer workflow

- [x] Limit automatic single-player registration to eligible manifests and test duplicate route prevention.
- [x] Centralize package discovery, imports, templates, static assets and custom cards.
- [x] Separate multiplayer and singleplayer game folders while preserving public URLs, IDs, save and statistics keys and service-worker scope.
- [ ] Organize shared engine modules, common frontend assets and tests separately as their responsibilities evolve.
- [ ] Before deployment, check for PythonAnywhere static mappings and external imports pointing at the old folders.
- [ ] Document game manifests, rules, actions, views, optional routes and themed UI with starter templates.
- [ ] Validate the template with a small example game that requires no custom networking or persistence.

## 7. Single-player games and tools

- [ ] Share per-user local and cloud saves, coalescing, offline recovery, conflict handling, schema migration, backups and import/export.
- [x] Nexus Dex. Defer encounter data, lazy-load remaining images, and debounce cloud saves.
- [ ] Pokémon Tower Defense. Consolidate saves, separate simulation, UI and admin tools, profile targeting and collisions.
- [ ] Gothic Survivors. Measure allocations, HUD refreshes, paused rendering, collisions and off-screen work.
- [ ] Impostor. Consolidate timers, improve reload recovery and share saves and word caching.
- [ ] Song Seeker. Prevent stale cloud restores, cache metadata and separate music integration from round logic.
- [x] UltraSong. Separate orders, uploads, downloads, guest access and library sync behind a store abstraction (`UltraSongStore` + `SQLiteUltraSongStore`).

## Verification log

- 2026-12-27 — Pre-GCP `main` cleanup and hardening after `tiefenfeuer` removal (`000a18b`). Integrated Nexus Dex deferred `EncounterData.json` + lazy images + debounced saves, `config.py` container-safe `detect_pythonanywhere()` + `BUNDLED_DATA_DIR`, `ProxyFix` + static asset `Cache-Control`, `storage/backup.py` disposable SQLite backup/restore, SDK `pagehide` teardown + `saveDebounced` + visibility-aware room-list polling (`song_guesser`, `geo_bingo`, `secret_hitler`), and `UltraSongStore` + `SQLiteUltraSongStore` abstraction. Fixed `order_ttl` timing flake in `StoreAbstractionTests.test_sqlite_store_direct`. Full isolated Python suite passed `162 passed, 12 warnings in 29.76s`; Node suite passed `19/19`. Ready to branch `feat/google-cloud-starter`.

- 2026-12-27 — Secret Hitler migration after checkpoint `09e2ddf`. 154 isolated Python tests passed with 12 warnings and 17 Node tests passed. Five- and ten-player Flask rooms covered concurrent votes, blind ballots, private hands, vetoes, executive powers, departures, team statistics and rematches. A separate local jsdom simulation exercised the actual game script and shared SDK with simulated HTTP replies, including a president reconnect and spectator view. Live five-player browser and production checks remain open.

- 2026-12-27 — Installed the missing Pusher client and pytest in the local Flask interpreter. The shared browser client stays on polling if the server cannot initialize Pusher. Geo Bingo checks once per second while visible in fallback mode. Three live version events reached an isolated WebSocket test channel. 136 isolated Python tests passed with 12 warnings and 16 Node tests passed. A full two-player latency check on PythonAnywhere remains open.

- 2026-12-27 — Geo Bingo migration after checkpoint `825f823`. 134 isolated Python tests passed with 12 warnings. All 15 Node tests passed. Tests include concurrent photo saves, spectator permissions, personal snapshots, deadline recovery, disagreement chat, scoring, departure during judging and rematch. Simulated Maps and Pusher covered delayed SDK loading, camera restoration and private refreshes. Live services and multi-worker delivery remain open.

- 2026-12-27 — Checkpoint `470ced4` before the Song Guesser migration. 126 isolated Python tests passed with 12 warnings. All 13 Node tests passed with simulated Pusher, including presence authentication options and cleanup.
- 2026-12-27 — Two local browser sessions with polling fallback verified Connect Four moves and departure, Battleship placement, fleet privacy, firing, reload and departure, and Song Guesser readiness, guessing, reveal, finish and lobby reset. Simulated a guest network interruption and reloaded after guessing. Both clients resumed within 0.05 seconds of the target in the silent audio test. Live Pusher and multiple production workers remain unverified.

- 2026-12-23 — Shared duel browser client. 118 Python tests passed with 12 warnings. All 12 Node tests passed using mock requests, Pusher and timers. Visible subscribed rooms now schedule two routine state checks per minute, down from 20. This excludes heartbeats, reconnects and recovery requests. Live browser, Pusher and multi-worker checks remain open.

- 2026-12-23 — Moved five online and seven standalone packages. All 2,888 package files matched the pre-move checksums. The 232 remaining Flask rules matched the baseline after removing five duplicate registrations. All 12 manifests, portal order, page handlers and redirects matched. Flask HEAD requests verified 2,846 asset paths and file sizes. The isolated suite passed 118 tests with 12 warnings. No deployment or data migration.

- 2026-12-23 — Resolved all five failures below and removed their expected-failure markers. Full isolated run yielded 103 passes and 12 warnings. Added coverage for either player leaving, a replacement match, Battleship battle-phase departure, simultaneous winning moves, rollback on statistics failure and a join racing room deletion. Node syntax and mocked DOM checks passed for both result screens, including lobby return, spectator controls and standard rematches. Live browser and Pusher checks remain open.

- 2026-12-23 — Added 28 multiplayer cases. Full isolated run yielded 92 passes, five strict expected failures and 12 warnings. The five cases reproduced duplicate spectators in Song Guesser and Geo Bingo, skipped forfeits in Connect Four and Battleship placement, and two accepted Connect Four requests on one turn.

- 2026-12-23 — Portal grouping and test repairs. All 69 tests passed in a disposable copy with 13 warnings (development secret fallback and duplicate ZIP entries). Flask tests covered card links, hidden games, empty groups and custom overrides. Browser and live multiplayer checks remain open.

- Starting revision `f57de83`. The original suite had two Geo Bingo import errors. Continuing collection yielded 63 passes and one Battleship sonar failure. The platform suite deletes lobby and heartbeat rows during teardown. Always use disposable storage and a copy without live credentials.
