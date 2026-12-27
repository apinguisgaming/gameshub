"""GameHub Games Package.

Provides centralized discovery, manifest registration, and automatic route wiring
for all colocated games in the games/ directory.
"""
import importlib
import logging
from pathlib import Path
import pkgutil
from typing import List, Optional
from flask import Flask
from jinja2 import ChoiceLoader, FileSystemLoader, PrefixLoader
from engine.registry import GameManifest, register_game, get_all_games, clear_registry
from engine.singleplayer import register_singleplayer_routes

logger = logging.getLogger(__name__)

CANONICAL_GAME_ORDER = [
    'impostor',
    'song_guesser',
    'secret_hitler',
    'connect_four',
    'battleship',
    'pokemon_tower',
    'gothic_survivors',
    'song_seeker',
    'nexus_dex',
    'geo_bingo',
]



GAME_TYPES = ("multiplayer", "singleplayer")


def _discover_packages():
    """Use the package exporting each manifest as the source for all game paths."""
    packages = {}
    for kind in GAME_TYPES:
        parent = Path(__file__).parent / kind
        for _, name, is_package in pkgutil.iter_modules([str(parent)]):
            if not is_package or name.startswith("_"):
                continue
            try:
                module = importlib.import_module(f".{kind}.{name}", package=__name__)
            except Exception:
                logger.exception("Could not import game %s.%s", kind, name)
                continue
            manifest = getattr(module, "MANIFEST", None)
            if not isinstance(manifest, GameManifest):
                logger.warning("Skipping %s.%s without a game manifest", kind, name)
                continue
            if manifest.id != name or manifest.game_type != kind:
                raise ValueError(f"Game {kind}/{name} must match its manifest ID and game type")
            if name in packages:
                raise ValueError(f"Duplicate game ID: {name}")
            packages[name] = module

    order = {name: index for index, name in enumerate(CANONICAL_GAME_ORDER)}
    return [packages[name] for name in sorted(packages, key=lambda n: (order.get(n, len(order)), n))]


def discover_games() -> List[GameManifest]:
    return [module.MANIFEST for module in _discover_packages()]


def game_template_loader(roots):
    """Keep existing template names and support game-specific partials with identical names."""
    loaders = {name: FileSystemLoader(str(root / "templates")) for name, root in roots.items()}
    return ChoiceLoader([PrefixLoader({"games": PrefixLoader(loaders)}), *loaders.values()])


def init_games_registry(app: Optional[Flask] = None) -> List[GameManifest]:
    packages = _discover_packages()
    clear_registry()
    for module in packages:
        register_game(module.MANIFEST)

    if app is not None:
        roots = {mod.MANIFEST.id: Path(mod.__file__).parent for mod in packages}
        app.extensions["game_roots"] = roots
        app.jinja_loader = ChoiceLoader([app.jinja_loader, game_template_loader(roots)])
        for module in packages:
            bp = getattr(module, "bp", None)
            if bp is not None:
                app.register_blueprint(bp, url_prefix=module.MANIFEST.route_prefix)
        register_singleplayer_routes(app, get_all_games())

    return get_all_games()
