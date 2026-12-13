"""Farsight's headless 5.4.8 (18414) game client: authserver login, worldserver session, characters,
enter world, keepalive, chat. Speaks the real game protocol; writes nothing to any database."""
from .auth import AuthError, Realm, login  # noqa: F401
from .world import Character, WorldError, WorldSession  # noqa: F401

__version__ = "0.1.0"
