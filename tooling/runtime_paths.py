"""Recipient-local path resolution; importing this module never writes state."""
from pathlib import Path
import json
import os


def vault_root() -> Path:
    value = os.environ.get('WIKI_VAULT_ROOT')
    if not value:
        config = Path(__file__).resolve().parent.parent / 'config.json'
        if not config.is_file():
            raise RuntimeError('Run install.py with --vault first, or set WIKI_VAULT_ROOT for an isolated test.')
        value = json.loads(config.read_text(encoding='utf-8'))['vault_root']
    result = Path(value).expanduser()
    if not result.is_absolute():
        raise ValueError('vault_root must be absolute')
    return result.resolve(strict=True)


def buildings_db() -> Path | None:
    value = os.environ.get('WIKI_BUILDINGS_DB')
    if not value:
        return None
    result = Path(value).expanduser()
    if not result.is_absolute() or not result.is_file():
        raise RuntimeError('Explicit WIKI_BUILDINGS_DB must be an existing absolute file')
    return result
