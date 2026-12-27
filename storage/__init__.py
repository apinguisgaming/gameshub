"""Storage package for GameHub."""
from typing import Optional
from config import STORAGE_BACKEND
from .base import BaseStorage

_storage_instance: Optional[BaseStorage] = None


def __getattr__(name: str):
    if name == 'SQLiteStorage':
        from .sqlite_adapter import SQLiteStorage
        return SQLiteStorage
    if name == 'FirestoreStorage':
        from .firestore_adapter import FirestoreStorage
        return FirestoreStorage
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def get_storage() -> BaseStorage:
    """Returns the configured storage singleton instance."""
    global _storage_instance
    if _storage_instance is None:
        backend = (STORAGE_BACKEND or 'sqlite').strip().lower()
        if backend == 'sqlite':
            from .sqlite_adapter import SQLiteStorage
            _storage_instance = SQLiteStorage()
        elif backend == 'firestore':
            from .firestore_adapter import FirestoreStorage
            _storage_instance = FirestoreStorage()
        else:
            raise ValueError(
                f"Unsupported STORAGE_BACKEND: {STORAGE_BACKEND}. Supported backends: 'sqlite', 'firestore'."
            )
    return _storage_instance

