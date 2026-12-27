# GameHub Modular Architecture

A unified, modular Flask gaming platform with single sign-on, multi-room multiplayer, real-time WebSocket state synchronization, and zero-boilerplate colocated game modules.

---

## Key Architectural Principles

1. **Colocated Game Modules (`games/<game_type>/<game_id>/`)**:
   Every game is a self-contained package owning its own:
   - `manifest.py`: Self-describing game metadata (title, route prefix, player count, icon, settings).
   - `templates/`: Game HTML templates.
   - `static/`: Game stylesheets, scripts, audio, and asset files.
   - `routes.py`: Game HTTP endpoints and action handlers (multiplayer).
   - `logic.py`: Game rules and state transitions.

2. **Zero-Boilerplate Auto-Discovery**:
   The engine automatically discovers all game packages in `games/`, loads their manifests, wires their templates, and registers their routes without modifying `flask_app.py`.

3. **Universal Multiplayer Engine (`engine/multiplayer.py`)**:
   - Out-of-the-box room lifecycle (`create`, `join`, `leave`, `heartbeat`, `state`, `rooms`).
   - Action Dispatch Engine (`POST /<room_code>/action` and `@bp.action('...')`).
   - Non-blocking Pusher WebSocket broadcasting with differential delta state patching (`_delta`).

4. **High-Performance Backend Core**:
   - Request-scoped SQLite connection pooling.
   - In-memory TTL authentication cache (drops token validation latency from 20ms to 0.1ms).
   - Non-blocking background Pusher dispatch via thread pool.
   - Batched stats transactions (`record_match_outcome`).

5. **Unified Frontend Client SDK (`static/common/sdk.js`)**:
   - `GameHub.auth`: Authenticated fetch with automatic token resolution (`X-Auth-Token`).
   - `GameHub.storage`: User-scoped cloud saves for singleplayer games.
   - `GameHub.multiplayer`: Room joining, leaving, action dispatch, heartbeat timer, and automatic WebSocket delta patching.

---

## Directory Structure

```text
├── flask_app.py             # Main entrypoint; auto-discovers games and registers platform services
├── config.py                # Centralized configuration (Pusher, DB, proxy, secrets)
├── test_platform.py         # Automated test suite (28/28 tests passing)
│
├── engine/                  # Core Engine Infrastructure
│   ├── registry.py          # Central game registry & GameManifest dataclass
│   ├── rooms.py             # Room lifecycle, code generation, capacity validation
│   ├── multiplayer.py       # Reusable MultiplayerBlueprint factory & action dispatcher
│   ├── delta.py             # Differential state diffing & client reconstruction
│   ├── broadcasting.py      # Non-blocking Pusher dispatch with thread pool
│   ├── heartbeat.py         # Player heartbeat and presence tracking
│   ├── stats.py             # Batch match outcomes & high-score recording
│   └── singleplayer.py      # Dynamic singleplayer auto-router & fallback shell
│
├── games/
│   ├── multiplayer/
│   │   ├── battleship/
│   │   ├── connect_four/
│   │   ├── geo_bingo/
│   │   ├── secret_hitler/
│   │   └── song_guesser/
│   └── singleplayer/
│       ├── gothic_survivors/
│       ├── impostor/
│       ├── nexus_dex/
│       ├── pokemon_tower/
│       ├── song_seeker/
│       ├── tiefenfeuer/
│       └── ultrasong/
│
├── storage/                 # Storage Adapter Layer
│   ├── base.py              # BaseStorage interface & OptimisticLockError
│   └── sqlite_adapter.py    # Request-scoped pooled SQLite connection adapter
│
├── apps/                    # Core Platform Applications
│   ├── auth/                # SSO authentication, token caching, decorators
│   └── api/                 # Cloud Save & Google Maps request logging
│
├── templates/               # Shared Platform Templates
│   ├── base.html            # Universal HTML base shell & script loader
│   ├── landing.html         # Landing portal & login modal
│   ├── game_shell.html      # Dynamic fallback shell for new games
│   └── cards/               # Handcrafted landing portal game card overrides
│
└── static/                  # Shared Static Assets
    ├── common/              # Universal client SDK, delta patcher, lobby controller
    ├── img/                 # Avatars & platform brand assets
    ├── landing/             # Landing portal styles & scripts
    └── sprites/             # Shared sprite sheets
```

---

## Adding a game package

Choose `games/multiplayer/` for online room games or `games/singleplayer/` for
a standalone page. Impostor runs on one device, so its package lives under
singleplayer and its portal section is multiplayer.

1. Create a package with a unique folder name matching the manifest ID. Set
   `game_type` to the parent folder name. Keep IDs stable for saves and scores.
2. Export `MANIFEST` from the package's `__init__.py`. Export `bp` for online
   games and any standalone pages that need extra endpoints. The single-player
   router supplies the main standalone page and aliases.
3. Put HTML in `templates/` and assets in `static/`. Keep public asset links
   at `/static/<game_id>/<file>`. The package path is internal.
4. For a custom portal card, add `templates/card.html` inside the package.
   A shared `templates/cards/<game_id>.html` takes precedence. Otherwise
   the portal generates the card from the manifest.

When deploying, update any server-side static mappings that point directly
at the old package directories. Preserve the public URL prefixes.

## Running the Automated Test Suite

Use the isolated runner from a Git checkout. Running the legacy suite directly
can delete all lobby and heartbeat records in the configured database.
The runner copies working files to a temporary directory, uses disposable SQLite
storage and excludes local service credentials.

```bash
uv run --no-project --with-requirements requirements.txt --with pytest python run_tests.py -q -rx
```

For a local development setup, run `python -m pip install -r requirements-dev.txt`
and then `python run_tests.py -q -rx`. The JavaScript tests use Node's built-in test runner.
Append `tests/test_multiplayer.py` to run only the multiplayer contracts.
See [the roadmap](ROADMAP.md) for verified milestones and remaining checks.

### Adding a two-player game

Use [Connect Four](games/multiplayer/connect_four/routes.py) as a small example and
[Battleship](games/multiplayer/battleship/routes.py) for player-specific views.
[DuelBlueprint](engine/duels.py) handles two seats, spectators, host transfer,
active-phase forfeits, version checks, winner statistics and public updates.

- Set `active_phases` to the statuses where an explicit departure ends the match.
- Provide a state factory and a sanitizer accepting an optional `for_player`.
  Without a player, return only information everyone in the room can see.
- Register actions with the blueprint. Validate permissions and game rules,
  mutate the supplied snapshot, then return a dictionary of extra response fields
  (empty is fine). Return a Flask error response on rejection.
- Set `status` to `finished` and supply the `winner` for a decisive result.
  Clear `stats_recorded` when starting the next match. The engine saves the room
  and result together, then broadcasts. Keep writes and broadcasts out of actions.
- A stale move returns HTTP 409. Refresh the room before the next decision.
  Only joins and departures retry automatically.

The suite covers
- Database schema & connection pooling
- Multi-tab token isolation & session security
- Cloud save user isolation
- Multiplayer room lifecycles & authorization
- Differential Pusher state broadcasts
- Progressive Google Maps API rate limiting & strike escalation
- Automatic zero-boilerplate game discovery & mounting

---

### Shared duel browser client

After a successful join, call `watchRoom(code, renderState)` on the game's
`GameHub.multiplayer` client. It subscribes to Pusher, sends a heartbeat every
15 seconds, and refreshes the snapshot on subscription, reconnect, tab return
and HTTP 409. Visible rooms check state every 30 seconds when subscribed and
every 3 seconds otherwise. Hidden tabs keep their heartbeat but skip polling.

Snapshots carry `_room_version`. Apply a delta only against its exact
`_base_version`. The client fetches the latest snapshot on a mismatch.
Use `stopWatching()` for local cleanup or `leaveRoom(code)` for a deliberate
departure. An explicit departure can forfeit an active duel.

Use `GameLobby.createRoomListController` for the room browser. Run the
simulated Pusher, lobby and network tests with `node --test tests/room_sync.test.js`.

### Adding a simultaneous round game

Use Song Guesser as the first example. Its routes supply a state factory,
public view and result records to `RoundBlueprint` in `engine/rounds.py`.
The engine expects players, spectators, host, scores and status. Store a
unique ID in `round.id` for games with nested phases or use a top-level
`round_id` for a single timed match like Geo Bingo. Send that ID as
`round_id` with actions so delayed requests cannot affect the next round.

Register game rules with `@blueprint.action(...)`. A handler takes state,
username and request data. Mutate the state and return a dictionary, or
return a Flask error response. Keep handlers free of external writes because
the engine can rerun them after a concurrent submission. It commits results
with the room and broadcasts the public view after a successful save.

For private data, pass a `player_view(state, username)` function to
`RoundBlueprint` and enable `playerView: true` in the browser SDK.
Pusher then carries only version notifications. Each member retrieves their
own view over authenticated HTTP. Geo Bingo uses this for exploration
photos and each player's current vote. Its `deadline_due` and `expire_phase`
hooks let heartbeats recover a missed timer, and `after_departure` updates
the vote threshold or moves the review to the next player.

Use `launch_round` for server timestamps. Song Guesser lets any player
request `advance` after a deadline, so a connected guest can continue if
the host goes offline. With no connected players, progression waits for
the next request. The browser uses `watchRoom` with `renderActions`,
`onPresence` and `onHeartbeat` to reconcile the same versioned state.

### Adding games with voting and private turns

Secret Hitler supplies a `turn_key(state)` to the round engine. The key
describes the phase, office holder, legislative step and executive action.
Ballots can arrive together because casting a vote leaves that key unchanged.
When the key changes, the engine generates a fresh `round_id`. Send the
current ID with actions so an old confirmation cannot discard a new hand.

Only the acting player receives `my_hand` or `my_action` in their HTTP view.
During voting, `votes` records who has voted. After counting, `last_result`
includes individual choices only if blind voting is off. The browser
compares election and reshuffle counters across snapshots for announcements.
An explicit departure, kick or timeout of the player assigned Hitler returns
the room to the lobby without awarding a win. A temporary disconnect has a
five-minute grace period.

Before deploying, finish active games and refresh open tabs. All five online
games use the shared client. Older Geo Bingo and Secret Hitler tabs expect
Pusher payloads that the new server replaces with version notifications.

## Running Locally

1. Install dependencies:
   ```bash
   python -m pip install -r requirements.txt
   ```

2. Start the application:
   ```bash
   python flask_app.py
   ```

3. Open `http://localhost:5000` in your browser.
