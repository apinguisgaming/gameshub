"""HTTP contracts for real game blueprints, SQLite and outgoing room events."""
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
from threading import Barrier
from unittest.mock import Mock

import pytest

import storage
from apps.auth.decorators import invalidate_auth_cache
from engine import broadcasting, heartbeat
from engine.delta import BroadcastTracker, apply_state_delta
from engine.registry import get_game
from flask_app import app
from games import discover_games
from storage.sqlite_adapter import SQLiteStorage


GAMES = [g.id for g in discover_games() if g.game_type == "multiplayer"]
DUELS = ["connect_four", "battleship"]


def ok(response):
    assert response.status_code == 200, response.get_data(as_text=True)
    return response.get_json()


@pytest.fixture(autouse=True)
def isolated_game(tmp_path, monkeypatch):
    db = SQLiteStorage(tmp_path / "rooms.db")
    monkeypatch.setattr(storage, "_storage_instance", db)
    monkeypatch.setitem(app.config, "TESTING", True)
    invalidate_auth_cache()
    # Execute the real payload builder synchronously, with no external delivery.
    publisher = Mock()
    monkeypatch.setattr(broadcasting, "get_pusher_client", lambda: publisher)
    monkeypatch.setattr(broadcasting, "broadcast_tracker", BroadcastTracker())
    monkeypatch.setattr(broadcasting, "_broadcast_pool", Mock(submit=lambda job: job()))
    yield publisher
    invalidate_auth_cache()


def client(name):
    db = storage.get_storage()
    user = db.get_user_by_username(name)
    user_id = user["id"] if user else db.create_user(name, "unused")
    browser = app.test_client()
    with browser.session_transaction() as session:
        session["user_id"] = user_id
    return browser


class Room:
    def __init__(self, game):
        self.game = get_game(game)
        self.host = client("Host")
        self.code = ok(self.host.post(self.game.route_prefix + "/create"))["room_code"]
        self.url = f"{self.game.route_prefix}/{self.code}"

    def state(self):
        return storage.get_storage().load_lobby(self.game.id, self.code)

    def join(self, name):
        player = client(name)
        ok(player.post(self.url + "/join"))
        return player

    def start(self):
        for i in range(1, self.game.min_players):
            self.join(f"Player{i}")
        ok(self.host.post(self.url + "/start_game"))
        assert self.state()["status"] != "lobby"


@pytest.mark.parametrize("game", GAMES)
def test_lobby_lifecycle(game):
    room = Room(game)
    listing = ok(room.host.get(room.game.route_prefix + "/rooms"))
    assert room.code in [entry["room_code"] for entry in listing["rooms"]]
    assert room.state()["players"] == ["Host"]
    assert room.host.post(room.url + "/start_game").status_code == 400
    guest = room.join("Guest")
    reconnected = room.join("Guest")
    assert room.state()["players"] == ["Host", "Guest"]
    before = room.state()
    assert guest.post(room.url + "/start_game").status_code == 403
    assert app.test_client().post(room.url + "/join", json={}).status_code == 401
    assert room.state() == before
    ok(room.host.post(room.url + "/leave"))
    state = ok(reconnected.get(room.url + "/state"))
    assert state["host"] == "Guest"
    assert state["players"] == ["Guest"]
    ok(reconnected.post(room.url + "/leave"))
    assert room.state() is None
    assert guest.get(room.url + "/state").status_code == 404


@pytest.mark.parametrize("game", GAMES)
def test_capacity_and_room_isolation(game):
    room = Room(game)
    other = Room(game)
    for i in range(1, room.game.max_players):
        room.join(f"Player{i}")
    full = room.state()["players"]
    response = client("Extra").post(room.url + "/join")
    if game in ("song_guesser", "secret_hitler"):
        assert response.status_code == 400
    else:
        ok(response)
        assert room.state()["spectators"] == ["Extra"]
    assert len(full) == room.game.max_players
    assert room.state()["players"] == full
    assert other.state()["players"] == ["Host"]
    assert not other.state().get("spectators")


@pytest.mark.parametrize("game", GAMES)
def test_active_room_reconnect_and_spectator(game):
    room = Room(game)
    room.start()
    before = room.state()
    player = room.join("Player1")
    viewer = room.join("Viewer")
    assert room.state()["players"] == before["players"]
    assert room.state()["spectators"] == ["Viewer"]
    assert room.state()["status"] == before["status"]
    assert viewer.post(room.url + "/start_game").status_code == 403
    ok(viewer.post(room.url + "/leave"))
    assert not room.state()["spectators"]
    assert ok(player.get(room.url + "/state"))["status"] == before["status"]


def test_heartbeat_timeout_recovery_and_eviction(monkeypatch):
    now = 1000
    monkeypatch.setattr(heartbeat, "time", Mock(time=lambda: now))
    args = ("connect_four", "ABCD")
    heartbeat.process_heartbeat(*args, "Guest")
    now += 46
    assert heartbeat.process_heartbeat(*args, "Host").offline_players == ["Guest"]
    assert not heartbeat.process_heartbeat(*args, "Guest").offline_players
    now += 301
    assert heartbeat.process_heartbeat(*args, "Host").kicked_players == ["Guest"]
    assert storage.get_storage().get_room_heartbeats(*args) == {"Host": now}


def test_connect_four_sync_result_and_restart(isolated_game):
    room = Room("connect_four")
    room.start()
    guest = client("Player1")
    viewer = room.join("Viewer")
    before = room.state()
    assert viewer.post(room.url + "/drop_disc", json={"col": 0}).status_code == 403
    assert guest.post(room.url + "/drop_disc", json={"col": 0}).status_code == 400
    assert room.state() == before
    for i in range(7):
        actor = guest if i % 2 else room.host
        reply = ok(actor.post(room.url + "/action", json={"action": "drop_disc", "col": i % 2}))
        stored, version = storage.get_storage().load_versioned_lobby("connect_four", room.code)
        assert reply["state"] == ok(viewer.get(room.url + "/state")) == {**stored, "_room_version": version}
    assert room.state()["winner"] == "Host"
    snapshot = {}
    for event in isolated_game.trigger.call_args_list:
        channel, _, payload = event.args
        assert channel == f"connect_four-{room.code}"
        if payload.get("_delta"):
            assert payload["_base_version"] == snapshot["_room_version"]
        snapshot = apply_state_delta(snapshot, payload) if payload.get("_delta") else deepcopy(payload)
    assert snapshot == ok(viewer.get(room.url + "/state"))
    assert "_room_version" not in room.state()
    assert room.host.post(room.url + "/drop_disc", json={"col": 0}).status_code == 400
    db = storage.get_storage()
    for name in ("Host", "Player1"):
        stats = db.get_stats(db.get_user_by_username(name)["id"], "connect_four")
        assert stats["games_played"] == 1
        assert stats["wins"] == int(name == "Host")
        assert stats["losses"] == int(name == "Player1")
    assert viewer.post(room.url + "/restart_game").status_code == 403
    ok(guest.post(room.url + "/restart_game"))
    state = room.state()
    assert state["status"] == "playing" and state["winner"] is None
    assert all(cell is None for row in state["board"] for cell in row)


def test_fleet_visible_only_to_owner(isolated_game):
    room = Room("battleship")
    room.start()
    fleet = ok(room.host.get("/battleship/random_fleet"))["fleet"]
    ok(room.host.post(room.url + "/confirm_fleet", json={"fleet": fleet}))
    assert ok(room.host.get(room.url + "/my_fleet"))["fleet"] == room.state()["fleets"]["Host"]
    for browser in (client("Player1"), room.join("Viewer")):
        assert not ok(browser.get(room.url + "/my_fleet"))["fleet"]
        assert not ok(browser.get(room.url + "/state"))["fleets"]["Host"]
    assert isolated_game.trigger.called
    for event in isolated_game.trigger.call_args_list:
        assert '"coords"' not in json.dumps(event.args[2])


@pytest.mark.parametrize("game", ["secret_hitler", "song_guesser"])
def test_hidden_information_in_snapshots_and_updates(game, isolated_game):
    room = Room(game)
    room.start()
    viewer = room.join("Viewer")
    public = ok(viewer.get(room.url + "/state"))
    assert isolated_game.trigger.called
    updates = [call.args[2] for call in isolated_game.trigger.call_args_list]
    if game == "secret_hitler":
        assert room.state()["roles"]
        for data in [public, *updates]:
            fields = data.get("changes", data)
            for key in ("roles", "all_roles", "deck", "hand", "action_payload"):
                assert not fields.get(key)
    else:
        assert room.state()["round"]["correct_answer"]
        for data in [public, *updates]:
            fields = data.get("changes", data)
            assert not fields.get("next_round_cache")
            assert not fields.get("round", {}).get("correct_answer")


@pytest.mark.parametrize("game", GAMES)
def test_spectator_rejoin_is_idempotent(game):
    room = Room(game)
    room.start()
    room.join("Viewer")
    room.join("Viewer")
    viewers = room.state()["spectators"]
    assert viewers == ["Viewer"]


@pytest.mark.parametrize("game", DUELS)
@pytest.mark.parametrize("leaver", ["Host", "Player1"])
def test_departure_awards_forfeit(game, leaver):
    room = Room(game)
    room.start()
    winner = "Host" if leaver == "Player1" else "Player1"
    for _ in range(2):
        ok(client(leaver).post(room.url + "/leave"))
    state = room.state()
    assert state["players"] == [winner]
    assert state["host"] == state["winner"] == winner
    assert state["forfeited_by"] == leaver
    assert state["status"] == "finished" and state["scores"][winner] == 1
    db = storage.get_storage()
    for name, result in ((winner, "wins"), (leaver, "losses")):
        stats = db.get_stats(db.get_user_by_username(name)["id"], game)
        assert stats[result] == stats["games_played"] == 1
    ok(client(winner).post(room.url + "/reset_lobby"))
    room.join("Replacement")
    ok(client(winner).post(room.url + "/start_game"))
    assert "forfeited_by" not in room.state()
    assert room.state()["players"] == [winner, "Replacement"]


@pytest.mark.parametrize("winning", [False, True])
def test_simultaneous_moves_on_same_turn(monkeypatch, isolated_game, winning):
    room = Room("connect_four")
    room.start()
    if winning:
        for _ in range(3):
            ok(room.host.post(room.url + "/drop_disc", json={"col": 0}))
            ok(client("Player1").post(room.url + "/drop_disc", json={"col": 1}))
    isolated_game.trigger.reset_mock()
    tabs = [client("Host"), client("Host")]
    loaded = Barrier(2, timeout=5)
    db = storage.get_storage()
    original = db.load_versioned_lobby

    def read_same_turn(*args, **kwargs):
        state = original(*args, **kwargs)
        assert state[0]["turn"] == "Host"
        loaded.wait()
        return state

    with monkeypatch.context() as race, ThreadPoolExecutor(max_workers=2) as pool:
        race.setattr(db, "load_versioned_lobby", read_same_turn)
        moves = [pool.submit(tab.post, room.url + "/drop_disc", json={"col": 0 if winning else col})
                 for col, tab in enumerate(tabs)]
        responses = [move.result() for move in moves]
    assert sorted(r.status_code for r in responses) == [200, 409]
    assert isolated_game.trigger.call_count == 1
    accepted = next(r for r in responses if r.status_code == 200)
    assert ok(accepted)["state"] == ok(room.host.get(room.url + "/state"))
    assert ok(accepted)["state"] == {**room.state(), "_room_version": db.load_versioned_lobby("connect_four", room.code)[1]}
    if winning:
        assert room.state()["winner"] == "Host"
        for name in ("Host", "Player1"):
            assert db.get_stats(db.get_user_by_username(name)["id"], "connect_four")["games_played"] == 1


def test_failed_result_write_rolls_back_room_and_stats(monkeypatch, isolated_game):
    room = Room("battleship")
    room.start()
    db = storage.get_storage()
    before = room.state()
    apply = db._apply_stats

    def fail_after_stats(conn, records):
        apply(conn, records)
        raise RuntimeError("Simulated database failure")

    isolated_game.trigger.reset_mock()
    monkeypatch.setattr(db, "_apply_stats", fail_after_stats)
    with pytest.raises(RuntimeError, match="Simulated database failure"):
        room.host.post(room.url + "/leave")
    assert room.state() == before
    assert not isolated_game.trigger.called
    for name in before["players"]:
        assert db.get_stats(db.get_user_by_username(name)["id"], "battleship") is None


def test_battleship_fleet_and_battle_forfeit():
    room = Room("battleship")
    room.start()
    viewer = room.join("Viewer")
    for player in (room.host, client("Player1")):
        fleet = ok(player.get("/battleship/random_fleet"))["fleet"]
        assert viewer.post(room.url + "/confirm_fleet", json={"fleet": fleet}).status_code == 403
        ok(player.post(room.url + "/confirm_fleet", json={"fleet": fleet}))
    assert room.state()["status"] == "battle"
    ok(viewer.post(room.url + "/leave"))
    assert room.state()["status"] == "battle"
    ok(room.host.post(room.url + "/leave"))
    assert room.state()["winner"] == "Player1"


def test_last_player_leave_rechecks_roster_before_deleting(monkeypatch):
    room = Room("connect_four")
    db = storage.get_storage()
    delete = db.delete_lobby

    def join_before_delete(game_id, code, expected_version):
        state = room.state()
        state["players"].append("Guest")
        db.save_lobby(game_id, code, state, player_count=2, expected_version=expected_version)
        delete(game_id, code, expected_version=expected_version)

    guest = client("Guest")
    monkeypatch.setattr(db, "delete_lobby", join_before_delete)
    ok(room.host.post(room.url + "/leave"))
    assert room.state()["players"] == ["Guest"]
    assert room.state()["host"] == "Guest"
    assert ok(guest.get(room.url + "/state"))["status"] == "lobby"


@pytest.mark.parametrize("action", ["force_start", "finish_game", "reset_game", "end_round"])
def test_song_guesser_nonhost_actions_forbidden(action):
    room = Room("song_guesser")
    room.start()
    guest = client("Player1")
    before = room.state()
    assert before["round"]["status"] == "preloading"
    assert guest.post(f"{room.url}/{action}").status_code == 403
    assert room.state() == before


def test_song_guesser_spectator_actions_forbidden():
    room = Room("song_guesser")
    room.start()
    viewer = room.join("Viewer")
    before = room.state()
    assert before["round"]["status"] == "preloading"
    assert viewer.post(room.url + "/player_ready").status_code == 403
    assert room.state() == before
    ok(room.host.post(room.url + "/player_ready"))
    ok(client("Player1").post(room.url + "/player_ready"))
    playing = room.state()
    assert playing["round"]["status"] == "playing"
    assert viewer.post(room.url + "/submit_guess", json={"guess_id": playing["round"]["correct_answer"]}).status_code == 403
    assert room.state() == playing


def test_song_guesser_ready_starts_round_once():
    room = Room("song_guesser")
    room.start()
    guest = client("Player1")
    assert room.state()["round"]["status"] == "preloading"
    ok(room.host.post(room.url + "/player_ready"))
    assert room.state()["round"]["status"] == "preloading"
    ok(guest.post(room.url + "/player_ready"))
    started = room.state()
    assert started["round"]["status"] == "playing"
    start_time = started["round"]["start_time"]
    assert start_time > 0
    ok(room.host.post(room.url + "/player_ready"))
    ok(guest.post(room.url + "/player_ready"))
    assert room.state()["round"]["status"] == "playing"
    assert room.state()["round"]["start_time"] == start_time


def test_song_simultaneous_answers_and_duplicate(monkeypatch, isolated_game):
    from games.multiplayer.song_guesser import routes
    room = Room("song_guesser")
    room.start()
    guest = client("Player1")
    ok(room.host.post(room.url + "/force_start"))
    current = room.state()["round"]
    data = {"guess_id": current["correct_answer"], "round_id": current["id"]}
    monkeypatch.setattr(routes, "time", Mock(time=lambda: current["start_time"] + 1))
    db = storage.get_storage()
    original = db.load_versioned_lobby
    first_version = original("song_guesser", room.code)[1]
    loaded = Barrier(2, timeout=5)

    def synchronized_read(*args):
        snapshot = original(*args)
        if snapshot[1] == first_version:
            loaded.wait()
        return snapshot

    isolated_game.trigger.reset_mock()
    with monkeypatch.context() as race, ThreadPoolExecutor(max_workers=2) as pool:
        race.setattr(db, "load_versioned_lobby", synchronized_read)
        guesses = [pool.submit(browser.post, room.url + "/submit_guess", json=data)
                   for browser in (room.host, guest)]
        replies = [ok(guess.result()) for guess in guesses]
    assert all(reply["result"] == "correct" for reply in replies)
    assert abs(replies[0]["points"] - replies[1]["points"]) == 25
    assert set(room.state()["round"]["guesses"]) == {"Host", "Player1"}
    before = room.state()
    repeated = ok(guest.post(room.url + "/submit_guess", json=data))
    assert repeated["result"] == "already_guessed"
    assert room.state() == before
    assert isolated_game.trigger.call_count == 2
    for view in [repeated["state"], ok(guest.get(room.url + "/state"))]:
        assert "guesses" not in view["round"] and "played_songs" not in view
        assert view["round"]["correct_answer"] is None


def test_song_deadlines_recovery_and_single_result(monkeypatch):
    from games.multiplayer.song_guesser import routes
    room = Room("song_guesser")
    guest = room.join("Guest")
    ok(room.host.post(room.url + "/update_settings", json={"key": "total_songs", "value": 1}))
    ok(room.host.post(room.url + "/start_game"))
    current = room.state()["round"]
    token = {"round_id": current["id"]}
    now = current["ready_deadline"] - 1
    monkeypatch.setattr(routes, "time", Mock(time=lambda: now))
    ok(guest.post(room.url + "/advance", json=token))
    assert room.state()["round"]["status"] == "preloading"
    now += 2
    ok(guest.post(room.url + "/advance", json=token))
    playing = room.state()["round"]
    assert playing["status"] == "playing"
    now = playing["end_time"]
    late = ok(guest.post(room.url + "/submit_guess", json={**token, "guess_id": playing["correct_answer"]}))
    assert late["result"] == "inactive"
    ok(guest.post(room.url + "/advance", json=token))
    assert room.state()["status"] == "reveal"
    now = room.state()["round"]["next_at"]
    for _ in range(2):
        ok(guest.post(room.url + "/advance", json=token))
    assert room.state()["status"] == "finished"
    db = storage.get_storage()
    assert db.get_stats(db.get_user_by_username("Guest")["id"], "song_guesser")["games_played"] == 1
    ok(room.host.post(room.url + "/reset_game"))
    ok(room.host.post(room.url + "/start_game"))
    assert guest.post(room.url + "/player_ready", json=token).status_code == 409
    assert not room.state()["round"]["ready_players"]


@pytest.mark.parametrize("available", [False, True])
def test_geo_bingo_advertises_publisher_availability(monkeypatch, available):
    import config
    for key in ("PUSHER_APP_ID", "PUSHER_KEY", "PUSHER_SECRET", "PUSHER_CLUSTER"):
        monkeypatch.setattr(config, key, "test")
    publisher = Mock() if available else config.DummyPusher()
    monkeypatch.setattr(config, "get_pusher_client", lambda: publisher)
    page = client("Host").get("/geo-bingo/")
    assert page.status_code == 200
    assert f"pusherAvailable: {json.dumps(available)}" in page.get_data(as_text=True)


def test_geo_bingo_nonhost_settings_forbidden():
    room = Room("geo_bingo")
    guest = room.join("Player1")
    before = room.state()
    assert before["status"] == "lobby"
    assert guest.post(room.url + "/update_settings", json={"item_count": 10, "time_limit": 300}).status_code == 403
    assert room.state() == before


def test_geo_bingo_spectator_actions_forbidden():
    room = Room("geo_bingo")
    room.start()
    viewer = room.join("Viewer")
    before = room.state()
    assert before["status"] == "playing"
    assert before["phase"] == "exploration"
    assert viewer.post(
        room.url + "/save_proof",
        json={"item_idx": 0, "pano_id": "viewer-pano", "lat": 0.0, "lng": 0.0},
    ).status_code == 403
    assert room.state() == before
    assert viewer.post(room.url + "/reset_game").status_code == 403
    assert room.state() == before
    guest = client("Player1")
    for idx in range(len(before["items"])):
        proof = {"item_idx": idx, "pano_id": f"pano-{idx}", "lat": 0.0, "lng": 0.0}
        ok(room.host.post(room.url + "/save_proof", json=proof))
        ok(guest.post(room.url + "/save_proof", json=proof))
    judging = room.state()
    assert judging["status"] == "judging"
    target = judging["judge_phase"]["target_player"]
    item_idx = judging["judge_phase"]["item_index"]
    assert viewer.post(
        room.url + "/submit_judgement",
        json={"target_player": target, "item_idx": item_idx, "approved": True},
    ).status_code == 403
    assert room.state() == judging


def test_geo_bingo_simultaneous_private_proofs(monkeypatch, isolated_game):
    room = Room("geo_bingo")
    room.start()
    guest = client("Player1")
    viewer = room.join("Viewer")
    db = storage.get_storage()
    original = db.load_versioned_lobby
    version = original("geo_bingo", room.code)[1]
    loaded = Barrier(2, timeout=5)

    def synchronized_read(*args):
        snapshot = original(*args)
        if snapshot[1] == version:
            loaded.wait()
        return snapshot

    isolated_game.trigger.reset_mock()
    with monkeypatch.context() as race, ThreadPoolExecutor(max_workers=2) as pool:
        race.setattr(db, "load_versioned_lobby", synchronized_read)
        requests = [pool.submit(browser.post, room.url + "/action", json={
            "action": "save_proof", "item_idx": 0, "pano_id": name + "-secret",
        }) for name, browser in [("Host", room.host), ("Player1", guest)]]
        for name, result in zip(("Host", "Player1"), requests):
            assert list(ok(result.result())["state"]["proofs"]) == [name]
    assert room.state()["completed_count"] == {"Host": 1, "Player1": 1}
    assert client("Outsider").get(room.url + "/state").status_code == 404
    assert isolated_game.trigger.call_count == 2
    for event in isolated_game.trigger.call_args_list:
        payload = event.args[2]
        assert set(payload.get("changes", payload)) == {"_room_version"}
    for browser, names in [(room.host, ["Host"]), (guest, ["Player1"]), (viewer, [])]:
        for view in (ok(browser.get(room.url + "/state")), ok(browser.post(room.url + "/join")),
                     ok(browser.post(room.url + "/heartbeat"))["state"]):
            assert list(view["proofs"]) == names
            assert view["_room_version"] == version + 2


@pytest.mark.parametrize("endpoint", ["save_proof", "heartbeat", "check_timer"])
def test_geo_bingo_deadline_commits_once(monkeypatch, isolated_game, endpoint):
    from games.multiplayer.geo_bingo import logic
    room = Room("geo_bingo")
    room.start()
    guest = client("Player1")
    before = room.state()
    monkeypatch.setattr(logic, "time", Mock(time=lambda: before["exploration_end_time"]))
    isolated_game.trigger.reset_mock()
    ok(guest.post(room.url + "/" + endpoint, json={"item_idx": 0, "pano_id": "late"}))
    assert room.state()["status"] == "judging"
    assert not room.state()["proofs"]["Player1"]
    ok(room.host.post(room.url + "/check_timer"))
    assert isolated_game.trigger.call_count == 1
    ok(room.host.post(room.url + "/reset_game"))
    ok(room.host.post(room.url + "/start_game"))
    assert guest.post(room.url + "/save_proof", json={
        "round_id": before["round_id"], "item_idx": 0, "pano_id": "old"
    }).status_code == 409
    assert not room.state()["proofs"]["Player1"]


def test_geo_bingo_disagreement_chat_results_and_rematch(monkeypatch):
    from games.multiplayer.geo_bingo import logic
    room = Room("geo_bingo")
    guest = room.join("Guest")
    ok(room.host.post(room.url + "/update_settings", json={"item_count": 3}))
    ok(room.host.post(room.url + "/start_game"))
    for bad in ["NaN", "xyz", 91]:
        assert guest.post(room.url + "/save_proof", json={
            "item_idx": 0, "pano_id": "bad", "lat": bad
        }).status_code == 400
    ok(guest.post(room.url + "/save_proof", json={"item_idx": 0, "pano_id": "good"}))
    end = room.state()["exploration_end_time"]
    monkeypatch.setattr(logic, "time", Mock(time=lambda: end))
    ok(room.host.post(room.url + "/check_timer"))
    for idx in range(3):
        for target in ["Host", "Guest"]:
            vote = {"target_player": target, "item_idx": idx, "approved": True}
            ok(room.host.post(room.url + "/submit_judgement", json=vote))
            if idx == 0 and target == "Host":
                view = ok(guest.post(room.url + "/submit_judgement", json={**vote, "approved": False}))["state"]
                assert view["active_review"]["is_disagreement"]
                assert view["active_review"]["my_vote"] is False
                ok(guest.post(room.url + "/send_chat", json={"message": "test"}))
                assert len(room.state()["chat_messages"]) == 1
            ok(guest.post(room.url + "/submit_judgement", json=vote))
    assert room.state()["winner"] == "Guest"
    assert room.state()["scores"] == {"Guest": 1, "Host": 0}
    assert guest.post(room.url + "/submit_judgement", json=vote).status_code == 400
    db = storage.get_storage()
    assert db.get_stats(db.get_user_by_username("Guest")["id"], "geo_bingo")["games_played"] == 1
    state = ok(guest.post(room.url + "/reset_game"))["state"]
    assert state["status"] == "lobby" and not state["chat_messages"] and not state["proofs"]
    assert state["settings"]["item_count"] == 3


def test_geo_bingo_judging_departures(monkeypatch):
    from games.multiplayer.geo_bingo import logic
    room = Room("geo_bingo")
    room.start()
    guest = client("Player1")
    end = room.state()["exploration_end_time"]
    monkeypatch.setattr(logic, "time", Mock(time=lambda: end))
    ok(guest.post(room.url + "/check_timer"))
    ok(room.host.post(room.url + "/leave"))
    state = room.state()
    assert state["host"] == "Player1"
    assert state["judge_phase"]["target_player"] == "Player1"
    assert state["judge_phase"]["item_index"] == 0


def test_secret_hitler_spectator_actions_forbidden():
    room = Room("secret_hitler")
    room.start()
    viewer = room.join("Viewer")
    before = room.state()
    assert before["status"] == "playing"
    assert before["phase"] == "nominating"
    president = before["players"][before["president_index"]]
    nominee = next(p for p in before["players"] if p != president)
    for endpoint, payload in (
        ("submit_vote", {"vote": "Ja"}),
        ("nominate_chancellor", {"nominee": nominee}),
        ("reset_game", {}),
        ("perform_action", {"target": nominee}),
    ):
        assert viewer.post(f"{room.url}/{endpoint}", json=payload).status_code == 403
        assert room.state() == before


def test_secret_hitler_nomination_authorization():
    room = Room("secret_hitler")
    room.start()
    before = room.state()
    assert before["status"] == "playing"
    assert before["phase"] == "nominating"
    president = before["players"][before["president_index"]]
    other = next(p for p in before["players"] if p != president)
    candidate = next(p for p in before["players"] if p not in (president, other))
    assert client(other).post(room.url + "/nominate_chancellor", json={"nominee": candidate}).status_code == 403
    assert room.state() == before
    assert client(president).post(room.url + "/nominate_chancellor", json={"nominee": president}).status_code == 400
    assert room.state() == before


def secret_government(count=5):
    room = Room("secret_hitler")
    for i in range(1, count):
        room.join(f"Player{i}")
    ok(room.host.post(room.url + "/start_game"))
    state = room.state()
    president = state["players"][state["president_index"]]
    nominee = next(p for p in state["players"] if p != president)
    return room, president, nominee


def set_secret_phase(room, **values):
    state = room.state()
    state.update(values)
    storage.get_storage().save_lobby("secret_hitler", room.code, state, status=state["status"],
                                     player_count=len(state["players"]))


@pytest.mark.parametrize("blind", [True, False])
def test_secret_simultaneous_votes_and_private_legislation(monkeypatch, isolated_game, blind):
    room, president, nominee = secret_government(10 if blind else 5)
    viewer = room.join("Watcher")
    settings = room.state()["settings"]
    settings["blind_voting"] = blind
    # Enact a fascist policy to exercise the different five- and ten-player boards.
    deck = room.state()["deck"]
    deck.remove("Fascist")
    deck.insert(2, "Fascist")
    set_secret_phase(room, settings=settings, deck=deck)
    players = {name: client(name) for name in room.state()["players"]}
    pres, chan = players[president], players[nominee]
    assert chan.post(room.url + "/submit_vote", json={"vote": "Nein"}).status_code == 409
    vote_state = ok(pres.post(room.url + "/nominate_chancellor", json={"nominee": nominee}))["state"]
    token = vote_state["round_id"]
    assert token
    votes = {name: "Nein" if name == president else "Ja" for name in players}
    ok(pres.post(room.url + "/submit_vote", json={"vote": "Nein", "round_id": token}))
    assert ok(viewer.get(room.url + "/state"))["votes"] == {president: True}
    assert pres.post(room.url + "/submit_vote", json={"vote": "Ja"}).status_code == 409
    db = storage.get_storage()
    original = db.load_versioned_lobby
    version = original("secret_hitler", room.code)[1]
    pending = [p for p in players if p != president]
    barrier = Barrier(len(pending), timeout=5)

    def synchronized_read(*args):
        snapshot = original(*args)
        if snapshot[1] == version:
            barrier.wait()
        return snapshot

    with monkeypatch.context() as race, ThreadPoolExecutor(max_workers=len(pending)) as pool:
        race.setattr(db, "load_versioned_lobby", synchronized_read)
        requests = [pool.submit(players[p].post, room.url + "/action", json={
            "action": "submit_vote", "vote": votes[p], "round_id": token
        }) for p in pending]
        for request in requests:
            ok(request.result())
    state = room.state()
    assert state["votes"] == votes and state["elections"] == 1
    assert len(state["deck"]) == 14 and len(state["hand"]) == 3
    public = ok(viewer.get(room.url + "/state"))
    assert public["last_result"]["details"] == ({} if blind else votes)
    assert public["votes"] == {} and "my_hand" not in public
    assert ok(pres.get(room.url + "/state"))["my_hand"] == state["hand"]
    assert "my_hand" not in ok(chan.post(room.url + "/heartbeat"))["state"]
    assert chan.post(room.url + "/chancellor_discard", json={"index": 0}).status_code == 409
    assert pres.post(room.url + "/president_discard", json={"index": 0, "round_id": token}).status_code == 409
    reply = ok(pres.post(room.url + "/president_discard", json={"index": 0}))
    assert "my_hand" not in reply["state"] and "hand" not in reply
    assert pres.post(room.url + "/president_discard", json={"index": 0}).status_code == 409
    assert ok(chan.post(room.url + "/join"))["my_hand"] == state["hand"][1:]
    ok(chan.post(room.url + "/chancellor_discard", data={"index": "0"}))
    after = room.state()
    assert not after["hand"]
    if len(players) == 10:
        assert after["phase"] == "executive_action" and after["pending_action"] == "investigate"
    else:
        assert after["phase"] == "nominating"
    assert after["liberal_board"] + after["fascist_board"] == 1
    for event in isolated_game.trigger.call_args_list:
        payload = event.args[2]
        assert set(payload.get("changes", payload)) == {"_room_version"}


@pytest.mark.parametrize("agree", [True, False])
def test_secret_veto_consent_and_refusal(agree):
    room, president, nominee = secret_government()
    pres, chan = client(president), client(nominee)
    set_secret_phase(room, phase="legislative", legislative_step="chancellor_session",
                     chancellor_nominee=nominee, hand=["Liberal", "Fascist"], fascist_board=5)
    ok(chan.post(room.url + "/call_veto"))
    assert not ok(pres.get(room.url + "/my_hand"))["hand"]
    assert chan.post(room.url + "/respond_to_veto", json={"consent": True}).status_code == 403
    ok(pres.post(room.url + "/respond_to_veto", json={"consent": agree}))
    if agree:
        assert room.state()["phase"] == "nominating" and room.state()["election_tracker"] == 1
        assert room.state()["discard_pile"] == ["Liberal", "Fascist"]
    else:
        assert room.state()["legislative_step"] == "chancellor_session"
        assert chan.post(room.url + "/propose_veto").status_code == 400
        ok(chan.post(room.url + "/chancellor_discard", json={"index": 1}))
        assert room.state()["liberal_board"] == 1


@pytest.mark.parametrize("power", ["investigate", "peek", "special_election", "execution"])
def test_secret_executive_actions(power):
    room, president, target = secret_government()
    pres, other = client(president), client(target)
    payload = room.state()["deck"][:3] if power == "peek" else None
    set_secret_phase(room, phase="executive_action", pending_action=power, action_payload=payload)
    assert other.post(room.url + "/perform_action", json={"target": president}).status_code == 403
    if power != "peek":
        assert pres.post(room.url + "/end_action").status_code == 409
        assert pres.post(room.url + "/perform_action", json={"target": president}).status_code == 400
        ok(pres.post(room.url + "/perform_action", json={"target": target}))
    if power in ("peek", "investigate"):
        assert not ok(other.get(room.url + "/my_action"))["payload"]
        assert "my_action" not in ok(other.get(room.url + "/state"))
        assert ok(pres.post(room.url + "/join"))["my_action"] == room.state()["action_payload"]
        assert pres.post(room.url + "/perform_action", json={"target": target}).status_code == 409
        ok(pres.post(room.url + "/end_action"))
        assert not room.state()["action_payload"]
    elif power == "execution":
        assert target in room.state()["dead_players"]
    else:
        assert ok(other.get(room.url + "/state"))["president"] == target


@pytest.mark.parametrize("policy", ["Liberal", "Fascist"])
def test_secret_team_result_once_and_reset(policy):
    room, president, nominee = secret_government()
    chan = client(nominee)
    viewer = room.join("Watcher")
    set_secret_phase(room, phase="legislative", legislative_step="chancellor_session",
                     chancellor_nominee=nominee, hand=[policy, policy], liberal_board=4, fascist_board=5)
    ok(chan.post(room.url + "/chancellor_discard", json={"index": 0}))
    assert chan.post(room.url + "/chancellor_discard", json={"index": 0}).status_code == 409
    state = room.state()
    assert state["status"] == "game_over"
    assert ok(viewer.get(room.url + "/state"))["all_roles"] == state["roles"]
    db = storage.get_storage()
    for name, role in state["roles"].items():
        stats = db.get_stats(db.get_user_by_username(name)["id"], "secret_hitler")
        assert stats["games_played"] == 1
        assert stats["wins"] == int((role == "Liberal") == (policy == "Liberal"))
    ok(room.host.post(room.url + "/reset_game"))
    assert not room.state()["roles"] and room.state()["status"] == "lobby"
    ok(room.host.post(room.url + "/start_game"))
    assert not room.state().get("stats_recorded")
    assert "all_roles" not in ok(viewer.get(room.url + "/state"))


def test_secret_kick_and_host_transfer():
    room, president, nominee = secret_government()
    ok(client(president).post(room.url + "/nominate_chancellor", json={"nominee": nominee}))
    target = nominee if nominee != "Host" else president
    ok(room.host.post(room.url + "/kick_player", json={"name": target}))
    assert client(target).get(room.url + "/state").status_code == 404
    assert ok(client(target).post(room.url + "/heartbeat"))["room_closed"]
    assert not ok(client(target).get(room.url + "/my_role"))["role"]
    assert room.state()["phase"] == "nominating"
    ok(room.host.post(room.url + "/leave"))
    assert room.state()["host"] in room.state()["players"]


@pytest.mark.parametrize("event", ["execution", "election", "leave"])
def test_secret_leader_outcome(event):
    room, _, _ = secret_government()
    state = room.state()
    leader = next(p for p, r in state["roles"].items() if r == "Hitler")
    president = next(p for p in state["players"] if p != leader)
    index = state["players"].index(president)
    if event == "leave":
        ok(client(leader).post(room.url + "/leave"))
        assert room.state()["status"] == "lobby"
        assert not room.state().get("stats_recorded")
        return
    if event == "execution":
        set_secret_phase(room, phase="executive_action", pending_action="execution", president_index=index)
        ok(client(president).post(room.url + "/perform_action", json={"target": leader}))
        assert room.state()["winner"] == "Liberals"
    else:
        set_secret_phase(room, president_index=index, fascist_board=3)
        ok(client(president).post(room.url + "/nominate_chancellor", json={"nominee": leader}))
        for name in state["players"]:
            ok(client(name).post(room.url + "/submit_vote", json={"vote": "Ja"}))
        assert room.state()["winner"] == "Fascists"
    assert room.state()["stats_recorded"] and room.state()["status"] == "game_over"


def test_secret_reveal_only_executed_when_enabled():
    room, _, _ = secret_government()
    state = room.state()
    target = next(p for p, role in state["roles"].items() if role == "Liberal")
    viewer = room.join("Watcher")
    set_secret_phase(room, dead_players=[target])
    assert "revealed_roles" not in ok(viewer.get(room.url + "/state"))
    set_secret_phase(room, settings={**state["settings"], "reveal_on_death": True})
    view = ok(viewer.get(room.url + "/state"))
    assert view["revealed_roles"] == {target: "Liberal"}
    assert "all_roles" not in view
