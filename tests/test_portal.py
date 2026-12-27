from unittest.mock import patch

from engine.registry import GameManifest
from flask_app import app
from games import discover_games


def test_portal_sections_preserve_links_and_game_types():
    games = [game for game in discover_games() if game.show_on_portal]
    with patch('engine.registry.get_all_games', return_value=games):
        response = app.test_client().get('/')
    assert response.status_code == 200
    html = response.get_data(as_text=True)
    sections = {
        key: html.split(f'id="heading-{key}"', 1)[1].split('</section>', 1)[0]
        for key in ('multiplayer', 'singleplayer', 'tools')
    }
    for game in games:
        link = f'href="{game.route_prefix}/"'
        assert html.count(link) == 1
        assert link in sections[game.display_section]
    assert 'Lokal (3-12)' in sections['multiplayer']
    assert next(g for g in games if g.id == 'impostor').game_type == 'singleplayer'
    assert 'Nexus<br>Dex' in sections['tools']
    assert 'Gothic<br>Survivors' in sections['singleplayer']


def test_hidden_games_and_empty_sections_are_omitted():
    games = [
        GameManifest('solo', 'Solo', 'New game', route_prefix='/solo'),
        GameManifest('hidden', 'Hidden', 'Hidden game', game_type='multiplayer',
                     route_prefix='/hidden', show_on_portal=False),
    ]
    with patch('engine.registry.get_all_games', return_value=games):
        html = app.test_client().get('/').get_data(as_text=True)
    assert 'href="/solo/"' in html
    assert 'href="/hidden/"' not in html
    assert 'heading-multiplayer' not in html
    assert 'heading-tools' not in html


def test_online_card_counts_follow_room_limits():
    games = [
        GameManifest('pair', 'Pair', '', game_type='multiplayer', route_prefix='/pair',
                     min_players=2, max_players=2),
        GameManifest('group', 'Group', '', game_type='multiplayer', route_prefix='/group',
                     min_players=3, max_players=8, tag='Multiplayer (outdated)'),
    ]
    with patch('engine.registry.get_all_games', return_value=games):
        html = app.test_client().get('/').get_data(as_text=True)
    assert 'Multiplayer (2)' in html and 'Multiplayer (3-8)' in html
    assert 'outdated' not in html
