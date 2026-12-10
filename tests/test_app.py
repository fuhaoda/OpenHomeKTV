import json
from pathlib import Path
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch

from werkzeug.test import Client
from werkzeug.wrappers import Response

import app as application
import pygame
from karaoke import Karaoke
from lib.get_platform import set_language
from lib.media import iter_media_files
from lib.vlcclient import PlaybackError


def make_library(root):
    library = Karaoke.__new__(Karaoke)
    library.state_lock = threading.RLock()
    library.playback_lock = threading.RLock()
    library.event_dirty = threading.Event()
    library.queue = []
    library.queue_json = '[]'
    library.media_paths = [str(root)]
    library.library_root = str(root)
    library.volume = 128
    library.vlcclient = None
    library.player_state = {}
    library.pending_audio_track_index = None
    library.pending_audio_track_cli_index = None
    library.song2vol = {}
    library.logical_volume = None
    library.normalize_vol = False
    library.save_delays = None
    library.delays = {}
    library.delays_dirty = False
    library.hide_splash_screen = True
    library.platform = 'osx'
    library.url = 'http://127.0.0.1:5232/'
    library.logo_path = library.default_logo_path
    library.initialize_catalog(cache_dir=Path(root) / '.catalog-cache')
    library.get_available_songs()
    return library


class ApplicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        set_language('en_US')

    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.root = Path(self.temporary.name)
        for name in ('Artist/Don\'t Stop.mp4', 'Artist/🎵.mp4', 'Artist/---song.mp4',
                     'Second/Don\'t Stop.mp4', 'Artist/literal%20name.mp4'):
            path = self.root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.touch()
        self.library = make_library(self.root)
        self.previous = application.K
        application.K = self.library
        self.addCleanup(setattr, application, 'K', self.previous)
        self.client = Client(application.app, Response)

    def test_all_browser_views_render_without_a_running_player(self):
        for route in ('/', '/home', '/f_home', '/queue', '/f_queue', '/browse',
                      '/f_browse', '/info', '/f_info', '/browse?letter=numeric',
                      '/f_browse?letter=numeric', '/browse?page=-1', '/browse?page=99999'):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 200)

    def test_duplicate_title_search_keeps_both_files(self):
        for route in ('/browse', '/f_browse'):
            response = self.client.get(route, query_string={'q': "Don't Stop"})
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.get_data(as_text=True).count('class=\'add-song-link'), 2)

    def test_date_browser_caches_metadata_and_tolerates_missing_video(self):
        missing = next(path for path in self.library.available_songs if '🎵' in path)
        Path(missing).unlink()
        with self.assertLogs(level='WARNING'):
            self.assertEqual(self.client.get('/browse?sort=date').status_code, 200)
        with patch('lib.catalog.os.stat', side_effect=AssertionError('Repeated media stat')):
            self.assertEqual(self.library.song_catalog.select(by_date=True), self.library.song_catalog.select(by_date=True))

    def test_literal_percent_filename_is_not_decoded_twice_when_removing(self):
        song = next(path for path in self.library.available_songs if '%20' in path)
        self.assertTrue(self.library.enqueue(song, 'Singer'))
        response = self.client.get('/queue/edit', query_string={'action': 'delete', 'song': song})
        self.assertEqual(response.status_code, 302)
        self.assertEqual(self.library.queue, [])

    def test_queue_notifications_show_the_title_without_its_directory(self):
        song = self.library.available_songs[0]
        self.library.enqueue(song, 'Singer')
        with patch.object(application, 'flash') as notification:
            self.client.get('/queue/edit', query_string={'action': 'delete', 'song': song})
        message = notification.call_args.args[0]
        self.assertIn(self.library.filename_from_path(song), message)
        self.assertNotIn(str(self.root), message)

    def test_enqueue_only_accepts_catalog_files_and_queue_endpoint_returns_data(self):
        first, second = [path for path in self.library.available_songs if "Don't Stop" in path]
        for song in (first, second):
            response = self.client.get('/enqueue', query_string={'song': song, 'user': '小明/Don\'t'})
            self.assertTrue(json.loads(response.get_data(as_text=True))['success'])
        denied = self.client.get('/enqueue', query_string={'song': '/outside/test.mp4', 'user': 'Singer'})
        self.assertFalse(json.loads(denied.get_data(as_text=True))['success'])
        queue = json.loads(self.client.get('/get_queue').get_data(as_text=True))
        self.assertEqual(len(queue), 2)
        self.assertEqual(queue[0]['title'], queue[1]['title'])

    def test_rename_accepts_slashes_and_quotes_without_path_routing(self):
        self.library.enqueue(self.library.available_songs[0], 'Old/Singer')
        response = self.client.post('/user_rename', data={'old_name': 'Old/Singer', 'new_name': '小明/Don\'"'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.library.queue[0]['user'], '小明/Don\'"')

    def test_song_selection_requires_a_valid_name_without_changing_queue(self):
        song = self.library.available_songs[0]
        for invalid in (None, '', '   ', 'abcdefghijk', '一二三四五六七八九十甲', 'A\nB'):
            with self.subTest(name=invalid):
                parameters = {'song': song}
                if invalid is not None:
                    parameters['user'] = invalid
                response = self.client.get('/enqueue', query_string=parameters)
                self.assertEqual(response.status_code, 400)
                self.assertFalse(response.json['success'])
                self.assertTrue(response.json['error'])
                self.assertEqual(self.library.queue, [])

    def test_name_is_trimmed_and_ten_unicode_characters_are_accepted(self):
        song = self.library.available_songs[0]
        response = self.client.get('/enqueue', query_string={'song': song, 'user': '  一二三四五六七八九十  '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.library.queue[0]['user'], '一二三四五六七八九十')

    def test_invalid_rename_does_not_update_existing_queue(self):
        self.library.enqueue(self.library.available_songs[0], 'Haoda')
        for name in ('', '   ', 'abcdefghijk', '一二三四五六七八九十甲', 'A\tB'):
            response = self.client.post('/user_rename', data={'old_name': 'Haoda', 'new_name': name})
            self.assertEqual(response.status_code, 400)
            self.assertEqual(self.library.queue[0]['user'], 'Haoda')
        self.assertEqual(self.client.post('/user_rename', json=[]).status_code, 400)

    def test_random_selection_requires_name_and_uses_it_for_songs(self):
        for user in (None, '', 'TooLongName!'):
            parameters = {'amount': 3}
            if user is not None:
                parameters['user'] = user
            self.assertEqual(self.client.get('/queue/addrandom', query_string=parameters).status_code, 400)
            self.assertEqual(self.library.queue, [])
        response = self.client.get('/queue/addrandom', query_string={'amount': 3, 'user': '  Haoda  '})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(self.library.queue), 3)
        self.assertEqual({song['user'] for song in self.library.queue}, {'Haoda'})

    def test_legacy_websocket_song_selection_cannot_bypass_name_limit(self):
        song = self.library.available_songs[0]
        application.wscmd('test-phone', 'addsongs abcdefghijk\t' + song)
        self.assertEqual(self.library.queue, [])
        application.wscmd('test-phone', 'addsongs Haoda\t' + song)
        self.assertEqual(self.library.queue[0]['user'], 'Haoda')

    def test_missing_and_invalid_arguments_return_client_errors(self):
        for route in ('/enqueue', '/queue/addrandom?amount=invalid', '/queue/edit?action=move',
                      '/queue/edit?action=unknown', '/queue/addrandom?amount=-1'):
            with self.subTest(route=route):
                self.assertEqual(self.client.get(route).status_code, 400)

    def test_playback_errors_are_reported_as_recoverable_service_errors(self):
        with patch.object(self.library, 'next_audio_track', side_effect=PlaybackError('Timed out starting VLC')):
            response = self.client.get('/next_audio_track')
        self.assertEqual(response.status_code, 503)
        self.assertFalse(response.json['success'])

    def test_refresh_publishes_new_catalog_without_reusing_old_date_cache(self):
        old = self.library.song_catalog
        (self.root / 'new.mpg').touch()
        started = threading.Event()
        proceed = threading.Event()
        scan = self.library.catalog_cache.refresh

        def slow_scan(previous, *, on_progress):
            started.set()
            if not proceed.wait(2):
                raise TimeoutError('test did not release the scan')
            return scan(previous, on_progress=on_progress)

        with patch.object(self.library.catalog_cache, 'refresh', side_effect=slow_scan) as refresh:
            try:
                response = self.client.get('/refresh', headers={'X-Requested-With': 'XMLHttpRequest'})
                self.assertEqual(response.status_code, 202)
                self.assertTrue(started.wait(1))
                self.assertEqual(self.client.get('/refresh').status_code, 302)
                status = self.client.get('/catalog_status').json
                self.assertTrue(status['refreshing'])
                self.assertEqual(status['song_count'], 5)
                browse = self.client.get('/f_browse')
                self.assertIn(b'Showing available songs', browse.data)
                self.assertNotIn(b'new.mpg', browse.data)
                refresh.assert_called_once_with(old, on_progress=self.library._record_catalog_progress)
            finally:
                proceed.set()

            self.wait_for_catalog()
        self.assertIsNot(self.library.song_catalog, old)
        self.assertEqual(len(self.library.available_songs), 6)
        self.assertIn(b'new.mpg', self.client.get('/browse').data)

    def wait_for_catalog(self):
        deadline = time.monotonic() + 2
        status = self.client.get('/catalog_status').json
        while status['refreshing'] and time.monotonic() < deadline:
            time.sleep(0.01)
            status = self.client.get('/catalog_status').json
        self.assertFalse(status['refreshing'])
        return status

    def test_first_scan_reports_found_count_then_uses_saved_songs_on_startup(self):
        cache_dir = self.root / '.fresh-cache'
        self.library.initialize_catalog(cache_dir=cache_dir)
        found_one = threading.Event()
        proceed = threading.Event()

        def slow_walk(*args, **kwargs):
            files = iter_media_files(*args, **kwargs)
            yield next(files)
            found_one.set()
            if not proceed.wait(2):
                raise TimeoutError('test did not release the scan')
            yield from files

        with patch('lib.catalog.iter_media_files', side_effect=slow_walk) as walk:
            self.library.request_catalog_refresh(if_empty=True)
            try:
                self.assertTrue(found_one.wait(1))
                self.library.request_catalog_refresh(if_empty=True)
                status = self.client.get('/catalog_status').json
                self.assertTrue(status['refreshing'])
                self.assertEqual(status['song_count'], 0)
                self.assertEqual(status['songs_found'], 1)
                for route in ('/home', '/f_home', '/info', '/f_info', '/browse', '/f_browse'):
                    with self.subTest(route=route):
                        markup = self.client.get(route).data
                        self.assertIn(b'Scanning the song library. Please wait', markup)
                        self.assertIn(b'data-catalog-found>1<', markup)
                self.assertEqual(walk.call_count, 1)
            finally:
                proceed.set()
            self.assertEqual(self.wait_for_catalog()['song_count'], 5)

        self.assertIn(b'data-catalog-total>5<', self.client.get('/f_info').data)
        self.library.initialize_catalog(cache_dir=cache_dir)
        with patch.object(self.library.catalog_cache, 'refresh') as refresh:
            self.library.request_catalog_refresh(if_empty=True)
            refresh.assert_not_called()
            status = self.client.get('/catalog_status').json
            self.assertFalse(status['refreshing'])
            self.assertEqual(status['song_count'], 5)

    def test_idle_catalog_pages_can_observe_a_scan_started_in_another_tab(self):
        for cached_count in (5, 0):
            if not cached_count:
                self.library.initialize_catalog(cache_dir=self.root / '.fresh-cache')
            for route in ('/home', '/f_home', '/info', '/f_info', '/browse', '/f_browse'):
                with self.subTest(route=route, cached_count=cached_count):
                    markup = self.client.get(route).data
                    self.assertIn(b'data-catalog-progress hidden', markup)
                    self.assertIn(b'fetch("/catalog_status"', markup)

    def test_desktop_splash_shows_progress_then_catalog_total(self):
        self.library.initialize_catalog(cache_dir=self.root / '.fresh-cache')
        self.library.hide_splash_screen = False
        self.library.hide_ip = True
        self.library.screen = pygame.Surface((800, 450))
        self.library.logo = pygame.Surface((10, 10))
        text = pygame.Surface((10, 10))
        with patch.object(self.library, 'render_font', return_value=(text, text.get_rect())) as render:
            self.library.catalog_refreshing = True
            for count in (1, 2):
                render.reset_mock()
                self.library._record_catalog_progress(count)
                self.library.render_splash_screen()
                labels = [call.args[1] for call in render.call_args_list]
                self.assertIn('Scanning the song library. Please wait…', labels)
                self.assertIn(f'Songs found so far: {count}', labels)
                self.assertNotIn('Total number of songs: 0', labels)

            render.reset_mock()
            self.library.get_available_songs()
            self.library.catalog_refreshing = False
            self.library.render_splash_screen()
            labels = [call.args[1] for call in render.call_args_list]
            self.assertIn('Total number of songs: 5', labels)
            self.assertNotIn('Scanning the song library. Please wait…', labels)

    def test_saved_empty_catalog_retries_at_startup_then_shows_manual_rescan(self):
        empty = self.root / 'empty'
        empty.mkdir()
        cache_dir = self.root / '.empty-cache'
        self.library.media_paths = [str(empty)]
        self.library.initialize_catalog(cache_dir=cache_dir)
        self.library.catalog_cache.refresh(None)
        self.library.initialize_catalog(cache_dir=cache_dir)
        self.assertIsNotNone(self.library.song_catalog.scanned_at)
        with patch.object(self.library.catalog_cache, 'refresh', wraps=self.library.catalog_cache.refresh) as refresh:
            self.library.request_catalog_refresh(if_empty=True)
            self.assertEqual(self.wait_for_catalog()['song_count'], 0)
            for route in ('/f_home', '/f_info', '/f_browse'):
                markup = self.client.get(route).data
                self.assertIn(b'No videos were found', markup)
                self.assertIn(b'data-catalog-retry href="/refresh"', markup)
            self.assertEqual(refresh.call_count, 1)

    def test_slow_initial_delay_read_does_not_block_browse_or_override_user_choice(self):
        self.library._initial_delays_ready = threading.Event()
        self.library._initial_delay_settings = (str(self.root / '.delays'), True)
        started = threading.Event()
        proceed = threading.Event()

        def slow_read(_filename):
            started.set()
            if not proceed.wait(2):
                raise TimeoutError('test did not release the settings read')
            return {'song.mp4': {'audio_delay': 0.5}}

        with patch.object(self.library, 'read_delay_settings', side_effect=slow_read):
            worker = threading.Thread(target=self.library.load_initial_delays, daemon=True)
            worker.start()
            try:
                self.assertTrue(started.wait(1))
                self.assertEqual(self.client.get('/f_browse').status_code, 200)
                self.assertEqual(self.client.get('/save_delays/false').status_code, 200)
            finally:
                proceed.set()
                worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertIsNone(self.library.save_delays)
        self.assertEqual(self.library.delays, {})

    def test_queue_updates_publish_even_during_song_switch(self):
        class StopLoop(BaseException):
            pass
        class Once:
            calls = 0
            def wait(self, timeout):
                self.calls += 1
                if self.calls > 1:
                    raise StopLoop()
            def clear(self):
                pass
        self.library.switchingSong = True
        self.library.event_dirty = Once()
        with patch.object(application, 'broadcast') as broadcast:
            with self.assertRaises(StopLoop):
                application.status_thread()
        broadcast.assert_any_call({'type': 'queue', 'data': []})
        self.assertEqual(broadcast.call_args.args[0]['data']['switching_song'], True)

    def test_page_and_playback_snapshot_are_available_during_audio_switch(self):
        self.library.switchingSong = True
        self.library.now_playing = '北京欢迎你'
        self.library.player_state = {'time': 25, 'length': 180, 'volume': 75}
        with patch.object(self.library, 'get_state', side_effect=AssertionError('Only the status worker polls VLC')):
            for path in ('/', '/home', '/f_home'):
                page = self.client.get(path)
                self.assertEqual(page.status_code, 200)
                self.assertEqual(page.headers['Cache-Control'], 'no-store')
            response = self.client.get('/nowplaying')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.json['now_playing'], '北京欢迎你')
        self.assertEqual(response.json['seektrack_value'], 25)
        self.assertTrue(response.json['switching_song'])

    def test_browser_refresh_does_not_wait_for_a_stalled_vlc_status_read(self):
        polling = threading.Event()
        release = threading.Event()

        def blocked_status():
            polling.set()
            release.wait(2)
            return {'time': 5, 'length': 180, 'state': 'playing'}

        status_read = Mock(side_effect=blocked_status)
        self.library.now_playing = '北京欢迎你'
        self.library.vlcclient = SimpleNamespace(is_running=lambda: True, is_transposing=False,
                                                 playback_generation=1, get_info_xml=status_read,
                                                 get_audio_track_info=lambda *_: (1, [1, 2], 'xml'))
        worker = threading.Thread(target=self.library.get_state)
        worker.start()
        try:
            self.assertTrue(polling.wait(1))
            self.assertEqual(self.client.get('/').status_code, 200)
            self.assertEqual(self.client.get('/f_home').status_code, 200)
            self.assertEqual(self.client.get('/nowplaying').json['now_playing'], '北京欢迎你')
            self.assertTrue(worker.is_alive())
            status_read.assert_called_once_with()
        finally:
            release.set()
            worker.join(2)
        self.assertEqual(self.client.get('/nowplaying').json['seektrack_value'], 5)

    def test_controls_report_busy_without_treating_zero_as_failure(self):
        with patch.object(self.library, 'vol_set', return_value=0):
            response = self.client.get('/vol/0')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.get_data(as_text=True), '0')
        with patch.object(self.library, 'set_audio_delay', return_value=0):
            self.assertEqual(self.client.get('/audio_delay/0').status_code, 200)
        with patch.object(self.library, 'pause', return_value=False):
            self.assertEqual(self.client.get('/pause').status_code, 409)
        with patch.object(self.library, 'queue_clear', return_value=False):
            self.assertEqual(self.client.get('/queue/edit?action=clear').status_code, 409)

    def test_drag_reorder_detects_concurrent_reorder_even_when_length_is_unchanged(self):
        songs = self.library.available_songs[:3]
        for song in songs:
            self.library.enqueue(song, 'Singer')
        self.assertTrue(self.library.queue_edit(songs[1], 'up'))
        before = [item['file'] for item in self.library.queue]
        response = self.client.post('/queue/edit', data={
            'action': 'move', 'from': '0', 'to': '2', 'size': '3', 'order': json.dumps(songs),
        })
        self.assertEqual(response.status_code, 409)
        self.assertEqual([item['file'] for item in self.library.queue], before)

    def test_drag_reorder_accepts_current_order_in_post_body(self):
        songs = self.library.available_songs[:3]
        for song in songs:
            self.library.enqueue(song, 'Singer')
        response = self.client.post('/queue/edit', data={
            'action': 'move', 'from': '0', 'to': '2', 'size': '3', 'order': json.dumps(songs),
        }, headers={'X-Requested-With': 'XMLHttpRequest'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual([item['file'] for item in self.library.queue], songs[1:] + songs[:1])


class ConfigurationTests(unittest.TestCase):
    def test_empty_local_configuration_falls_back_to_main(self):
        with tempfile.TemporaryDirectory() as root:
            directory = Path(root)
            (directory / 'media_paths.conf').write_text('mv_path_0=Artist/Album\n', encoding='utf-8')
            (directory / 'media_paths.local.conf').write_text('# Empty local override\n', encoding='utf-8')
            self.assertEqual(application.load_media_paths(root), [str(directory / 'Artist/Album')])
            (directory / 'media_paths.local.conf').write_text('mv_path_0=Local/唱歌\n', encoding='utf-8')
            self.assertEqual(application.load_media_paths(root), [str(directory / 'Local/唱歌')])

    def test_missing_configurations_return_no_explicit_roots(self):
        with tempfile.TemporaryDirectory() as root:
            self.assertEqual(application.load_media_paths(root), [])

    def test_language_resources_are_independent_of_working_directory(self):
        import os
        previous = os.getcwd()
        languages = getattr(os, 'langs', None)
        try:
            with tempfile.TemporaryDirectory() as root:
                os.chdir(root)
                if hasattr(os, 'langs'):
                    del os.langs
                set_language(None)
                self.assertIn('en_US', os.langs)
        finally:
            os.chdir(previous)
            if languages is not None:
                os.langs = languages
            set_language('en_US')


if __name__ == '__main__':
    unittest.main()
