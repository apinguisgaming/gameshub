"""Compatibility checks for package discovery and public game URLs."""
from pathlib import Path

from flask import template_rendered
import pytest

from apps.auth.decorators import invalidate_auth_cache
from flask_app import app
from games import discover_games, game_template_loader
import storage


GAMES = {game.id: game for game in discover_games()}


def test_existing_game_ids_are_preserved():
    assert {
        "battleship", "connect_four", "geo_bingo", "secret_hitler", "song_guesser",
        "gothic_survivors", "impostor", "nexus_dex", "pokemon_tower", "song_seeker",
        "tiefenfeuer", "ultrasong",
    } <= GAMES.keys()


@pytest.fixture
def signed_in(tmp_path, monkeypatch):
    db = storage.SQLiteStorage(tmp_path / "layout.db")
    monkeypatch.setattr(storage, "_storage_instance", db)
    invalidate_auth_cache()
    client = app.test_client()
    with client.session_transaction() as session:
        session["user_id"] = db.create_user("LayoutTester", "unused")
    yield client
    invalidate_auth_cache()


@pytest.mark.parametrize("game_id", GAMES)
def test_game_page_and_static_url(game_id, signed_in):
    game = GAMES[game_id]
    root = app.extensions["game_roots"][game_id]
    assert root == Path(app.root_path) / "games" / game.game_type / game_id
    page = game.route_prefix.rstrip("/") + "/"
    rules = [r for r in app.url_map.iter_rules() if r.rule == page and "GET" in r.methods]
    assert len(rules) == 1
    assert (rules[0].endpoint == f"game_{game_id}") == (game.game_type == "singleplayer")
    rendered = []

    def capture(sender, template, **kwargs):
        rendered.append(template.name)

    with template_rendered.connected_to(capture, app):
        for url in (page, page.rstrip("/"), *game.aliases):
            rendered.clear()
            assert signed_in.get(url, follow_redirects=True).status_code == 200
            assert rendered == [game.template]

    static = root / "static"
    asset = next(static.glob("*.js"), None)
    if asset:
        with signed_in.get(f"/static/{game_id}/{asset.name}") as response:
            assert response.status_code == 200
            assert response.data == asset.read_bytes()


def test_additional_pages_and_offline_scope(signed_in):
    for path in ("/pokemon-tower/editor", "/gothic-survivors/creator"):
        assert signed_in.get(path).status_code == 200
    with signed_in.get("/tiefenfeuer/sw.js") as response:
        assert response.status_code == 200
        assert response.cache_control.no_cache
        assert response.data == (app.extensions["game_roots"]["tiefenfeuer"] / "static/sw.js").read_bytes()


def test_local_card_uses_its_own_game_namespace(tmp_path, monkeypatch):
    for game_id in ("connect_four", "battleship"):
        root = tmp_path / game_id
        (root / "templates").mkdir(parents=True)
        (root / "templates/card.html").write_text(f"LOCAL-{game_id}", encoding="utf8")
        monkeypatch.setitem(app.extensions["game_roots"], game_id, root)
    from jinja2 import ChoiceLoader
    monkeypatch.setattr(app.jinja_env, "cache", {})
    monkeypatch.setattr(app, "jinja_loader", ChoiceLoader([
        game_template_loader(app.extensions["game_roots"]), app.jinja_loader,
    ]))
    html = app.test_client().get("/").get_data(as_text=True)
    assert html.count("LOCAL-connect_four") == html.count("LOCAL-battleship") == 1
