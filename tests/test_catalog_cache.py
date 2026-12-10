import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from lib.catalog_cache import CatalogCache


class CatalogCacheTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.media = self.root / 'tracks'
        self.media.mkdir()
        self.directory = self.root / 'cache'
        self.cache = CatalogCache([self.media], self.directory)

    def video(self, name):
        path = self.media / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
        return str(path)

    def test_loads_15000_song_snapshot_without_touching_the_media_filesystem(self):
        paths = [str(self.media / f'目录{number // 90}' / f'歌曲{number:05d}.mkv') for number in range(15000)]
        with patch('lib.catalog.iter_media_files', return_value=iter(paths)):
            fresh = self.cache.refresh(None)
        with patch('lib.media.os.scandir', side_effect=AssertionError('Traversed media filesystem')), \
                patch('lib.media.os.path.realpath', side_effect=AssertionError('Resolved media paths')), \
                patch('lib.catalog.os.stat', side_effect=AssertionError('Read media timestamps')):
            cached = CatalogCache([self.media], self.directory).load()
        self.assertEqual(cached.songs, fresh.catalog.songs)
        self.assertEqual(cached.scanned_at, fresh.catalog.scanned_at)
        self.assertEqual(cached.select(query='歌曲00123'), [paths[123]])
        self.assertEqual(len(cached.song_set), 15000)

    def test_refresh_retains_full_snapshot_on_partial_failure_then_updates(self):
        first = self.video('original.mp4')
        nested = self.video('flaky/song.mpg')
        previous = self.cache.refresh(None).catalog
        previous_snapshot = self.cache.path.read_bytes()
        Path(first).unlink()
        added = self.video('newly-added.mkv')

        original_scandir = os.scandir

        def flaky_scan(path):
            if Path(path).name == 'flaky':
                raise PermissionError(path)
            return original_scandir(path)

        with self.assertLogs(level='WARNING'), patch('lib.media.os.scandir', side_effect=flaky_scan):
            failed = self.cache.refresh(previous)
        self.assertIs(failed.catalog, previous)
        self.assertEqual(failed.failures, (str(self.media),))
        self.assertEqual(self.cache.path.read_bytes(), previous_snapshot)

        restored = self.cache.refresh(failed.catalog)
        self.assertEqual(restored.failures, ())
        self.assertCountEqual(restored.catalog.songs, [nested, added])
        self.assertEqual(self.cache.load().songs, restored.catalog.songs)

    def test_cold_partial_snapshot_is_usable_in_memory_and_is_not_saved(self):
        existing = self.video('song.mp4')
        missing = self.root / 'missing'
        cache = CatalogCache([self.media, missing], self.directory)
        self.assertIsNone(cache.load())
        with self.assertLogs(level='WARNING'):
            result = cache.refresh(None)
        self.assertEqual(result.catalog.songs, (existing,))
        self.assertEqual(result.failures, (str(missing),))
        self.assertIsNone(result.catalog.scanned_at)
        self.assertFalse(cache.path.exists())

    def test_partial_scan_can_fill_an_empty_snapshot_in_memory(self):
        other = self.root / 'other'
        other.mkdir()
        cache = CatalogCache([self.media, other], self.directory)
        cache.refresh(None)
        previous = cache.load()
        self.assertEqual(previous.songs, ())
        other.rmdir()
        found = self.video('song.mp4')

        with self.assertLogs(level='WARNING'):
            result = cache.refresh(previous)

        self.assertEqual(result.catalog.songs, (found,))
        self.assertEqual(result.failures, (str(other),))
        self.assertEqual(cache.load().songs, ())

    def test_overlapping_roots_keep_order_and_never_duplicate_cached_songs(self):
        first = self.video('parent.mp4')
        second = self.video('nested/child.mp4')
        nested = self.media / 'nested'
        one = CatalogCache([nested, self.media], self.directory)
        two = CatalogCache([self.media, nested], self.directory)
        self.assertNotEqual(one.path, two.path)
        self.assertEqual(one.refresh(None).catalog.songs, (second, first))
        self.assertIsNone(two.load())
        self.assertEqual(one.load().songs, (second, first))

    @unittest.skipUnless(os.name == 'posix', 'double-slash POSIX absolute path')
    def test_absolute_paths_with_double_slash_round_trip(self):
        first = self.video('song.mp4')
        cache = CatalogCache(['/' + str(self.media)], self.directory)
        cache.refresh(None)
        self.assertEqual(cache.load().songs, ('/' + first,))

    def test_bad_or_mismatched_snapshots_do_not_break_startup(self):
        self.video('song.mp4')
        self.cache.refresh(None)
        original = self.cache.path.read_text()
        for change in ('invalid JSON', 'wrong schema', 'outside root', 'unsupported file'):
            with self.subTest(change=change):
                snapshot = json.loads(original)
                if change == 'invalid JSON':
                    serialized = '{'
                else:
                    if change == 'wrong schema':
                        snapshot['signature']['schema'] = 0
                    elif change == 'outside root':
                        snapshot['groups'][0][0] = str(self.root / 'tracks-other' / 'outside.mp4')
                    else:
                        snapshot['groups'][0][0] = str(self.media / 'plaintext.txt')
                    serialized = json.dumps(snapshot)
                self.cache.path.write_text(serialized)
                with self.assertLogs(level='WARNING'):
                    self.assertIsNone(self.cache.load())

    def test_unwritable_cache_still_returns_fresh_catalog_without_partial_write(self):
        first = self.video('song.mp4')
        self.cache.refresh(None)
        previous_snapshot = self.cache.path.read_bytes()
        added = self.video('new-song.mp4')
        with self.assertLogs(level='WARNING'), patch('lib.catalog_cache.os.replace', side_effect=PermissionError):
            result = self.cache.refresh(None)
        self.assertCountEqual(result.catalog.songs, [first, added])
        self.assertEqual(result.failures, ())
        self.assertEqual(self.cache.path.read_bytes(), previous_snapshot)
        self.assertEqual(list(self.directory.iterdir()), [self.cache.path])


if __name__ == '__main__':
    unittest.main()
