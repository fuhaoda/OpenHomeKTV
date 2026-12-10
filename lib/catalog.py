"""An immutable song listing with lazy, per-refresh filesystem metadata caches."""

import logging
import os
import threading
import time

from unidecode import unidecode

from lib.media import iter_media_files, media_title


class MediaCatalog:
    def __init__(self, media_paths, *, groups=None, scanned_at=None, on_progress=None):
        self.media_paths = tuple(os.fspath(path) for path in media_paths)
        self.scan_failures = ()
        if groups is None:
            groups, self.scan_failures = self._scan(on_progress)
            if self.media_paths and not self.scan_failures:
                scanned_at = time.time()
        self.scanned_at = scanned_at
        self.sort_names = {}
        self.search_names = {}
        sorted_groups = []
        for group in groups:
            for filename in group:
                title = media_title(filename)
                translated = unidecode(title).lower().lstrip()
                while translated and not translated[0].isalnum():
                    translated = translated[1:]
                self.sort_names[filename] = translated
                self.search_names[filename] = title.casefold()
            sorted_groups.append(tuple(sorted(group, key=lambda filename: (self.sort_names[filename], filename))))
        self.groups = tuple(sorted_groups)
        self.songs = tuple(filename for group in self.groups for filename in group)
        self.song_set = frozenset(self.songs)
        self._created_times = {}
        self._metadata_lock = threading.RLock()
        self._date_order = None

    def _scan(self, on_progress):
        groups = []
        seen_directories = set()
        failures = set()
        songs_found = 0
        for root in self.media_paths:
            group = []
            for song in iter_media_files(root, seen_directories, on_error=lambda: failures.add(root)):
                group.append(song)
                songs_found += 1
                if on_progress is not None:
                    on_progress(songs_found)
            groups.append(group)
        return groups, tuple(root for root in self.media_paths if root in failures)

    def select(self, query="", letter=None, by_date=False):
        candidates = self.songs
        if query:
            folded = query.casefold()
            candidates = [song for song in candidates if folded in self.search_names[song]]
        elif letter == "numeric":
            candidates = [song for song in candidates if not self.sort_names[song][:1].isalpha()]
        elif letter:
            candidates = [song for song in candidates if self.sort_names[song].startswith(letter.lower())]
        return self.by_date(candidates) if by_date else candidates

    def by_date(self, candidates):
        complete_catalog = candidates is self.songs
        with self._metadata_lock:
            if complete_catalog and self._date_order is not None:
                return self._date_order
        for song in candidates:
            with self._metadata_lock:
                if song in self._created_times:
                    continue
            try:
                created = os.stat(song).st_ctime
            except OSError as exc:
                logging.warning("Skipping unavailable video %s: %s", song, exc)
                created = None
            with self._metadata_lock:
                self._created_times.setdefault(song, created)
        with self._metadata_lock:
            result = tuple(sorted(
                (song for song in candidates if self._created_times[song] is not None),
                key=lambda song: (self._created_times[song], song), reverse=True,
            ))
            if complete_catalog:
                self._date_order = result
        return result
