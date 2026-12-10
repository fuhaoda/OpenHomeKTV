"""Local last-known-good catalog snapshots for fast startup."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sys
import tempfile

from constants import media_types
from lib.catalog import MediaCatalog


SCHEMA_VERSION = 1


def default_cache_dir():
    if sys.platform == 'darwin':
        return Path.home() / 'Library' / 'Caches' / 'OpenHomeKTV'
    if os.name == 'nt':
        local = os.environ.get('LOCALAPPDATA')
        base = Path(local) if local and os.path.isabs(local) else Path.home() / 'AppData' / 'Local'
        return base / 'OpenHomeKTV' / 'Cache'
    xdg = os.environ.get('XDG_CACHE_HOME')
    base = Path(xdg) if xdg and os.path.isabs(xdg) else Path.home() / '.cache'
    return base / 'OpenHomeKTV'


@dataclass(frozen=True)
class CatalogRefresh:
    catalog: MediaCatalog
    failures: tuple[str, ...]


class CatalogCache:
    def __init__(self, media_paths, cache_dir=None):
        # Lexical normalization keeps even an offline network mount off the
        # snapshot load path. The scanner resolves root aliases in the worker.
        self.media_paths = tuple(os.path.abspath(path) for path in media_paths)
        self._signature = {
            'schema': SCHEMA_VERSION,
            'roots': list(self.media_paths),
            'extensions': sorted(media_types),
        }
        key = hashlib.sha256(json.dumps(self._signature, sort_keys=True).encode('ascii')).hexdigest()
        if cache_dir is None:
            cache_dir = os.environ.get('OPENHOMEKTV_CACHE_DIR') or default_cache_dir()
        self.path = Path(cache_dir).expanduser() / f'catalog-{key}.json'

    def load(self):
        try:
            with self.path.open(encoding='utf-8') as stream:
                snapshot = json.load(stream)
            scanned_at, groups = self._validate(snapshot)
        except FileNotFoundError:
            return None
        except (OSError, ValueError, RecursionError) as exc:
            logging.warning('Ignoring unavailable catalog snapshot %s: %s', self.path, exc)
            return None
        return MediaCatalog(self.media_paths, groups=groups, scanned_at=scanned_at)

    def _validate(self, snapshot):
        if not isinstance(snapshot, dict) or snapshot.get('signature') != self._signature:
            raise ValueError('catalog snapshot does not match the configured library')
        scanned_at = snapshot.get('scanned_at')
        if type(scanned_at) not in (int, float) or not 0 < scanned_at < math.inf:
            raise ValueError('invalid catalog scan time')
        groups = snapshot.get('groups')
        if not isinstance(groups, list) or len(groups) != len(self.media_paths):
            raise ValueError('invalid catalog file groups')
        seen = set()
        for root, group in zip(self.media_paths, groups):
            if not isinstance(group, list):
                raise ValueError('invalid catalog file group')
            directory_prefix = os.path.join(root, '')
            for filename in group:
                if (not isinstance(filename, str) or '\0' in filename or filename in seen
                        or not filename.startswith(directory_prefix) or os.path.normpath(filename) != filename
                        or os.path.splitext(filename)[1].lower() not in media_types):
                    raise ValueError('invalid or duplicate catalog filename')
                seen.add(filename)
        return scanned_at, groups

    def refresh(self, previous):
        candidate = MediaCatalog(self.media_paths)
        failures = candidate.scan_failures
        if failures:
            # A share can disappear halfway through a recursive scan. Keep the
            # whole previous snapshot so overlapping roots stay consistent too.
            if previous is not None and previous.media_paths == self.media_paths:
                if previous.scanned_at is not None or previous.songs:
                    return CatalogRefresh(previous, failures)
        elif candidate.scanned_at is not None:
            self._save(candidate)
        return CatalogRefresh(candidate, failures)

    def _save(self, catalog):
        temporary = None
        try:
            self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode='w', encoding='utf-8', dir=self.path.parent, prefix='catalog-', delete=False,
            ) as stream:
                temporary = Path(stream.name)
                json.dump({
                    'signature': self._signature,
                    'scanned_at': catalog.scanned_at,
                    'groups': catalog.groups,
                }, stream, separators=(',', ':'))
            os.replace(temporary, self.path)
            temporary = None
        except OSError as exc:
            logging.warning('Unable to save catalog snapshot %s: %s', self.path, exc)
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError:
                    logging.debug('Unable to remove temporary catalog %s', temporary, exc_info=True)
