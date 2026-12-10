from __future__ import annotations

import os, sys, random, time, json
import logging, socket, subprocess, threading
import shutil
import gzip
import warnings
import ast
import math
import re
import tempfile
from subprocess import check_output
from collections import *
from dataclasses import dataclass, replace
from functools import wraps

from lib.media import media_title
from lib.catalog import MediaCatalog
from lib.catalog_cache import CatalogCache
from lib.names import normalize_user_name, UserNameError

# pygame 2.5.x imports pkg_resources during startup, which emits a deprecation
# warning under modern setuptools. Narrowly suppress that third-party warning
# so real app warnings remain visible.
warnings.filterwarnings(
	"ignore",
	message="pkg_resources is deprecated as an API.*",
	category=UserWarning,
	module="pygame.pkgdata",
)
import pygame
import qrcode
import arabic_reshaper
from bidi.algorithm import get_display
from unidecode import unidecode
from lib import vlcclient
from lib.get_platform import *

if get_platform() != "windows":
	from signal import SIGALRM, alarm, signal

from lib.events import ip2websock, ip2pane, ws_send, flash


@dataclass(frozen=True)
class _AudioPlayback:
	current_track: int
	track_ids: tuple[int, ...]
	position: float
	length: float
	state: str
	rate: float
	volume: float | None
	played_audio_buffers: int | None


def synchronized_state(method):
	@wraps(method)
	def wrapper(self, *args, **kwargs):
		with self.state_lock:
			return method(self, *args, **kwargs)
	return wrapper


def serialized_playback(method):
	"""Serialize player transitions without making other requests wait on VLC."""
	@wraps(method)
	def wrapper(self, *args, **kwargs):
		if not self.playback_lock.acquire(blocking=False):
			return False
		try:
			return method(self, *args, **kwargs)
		finally:
			self.playback_lock.release()
	return wrapper


def cleanse_modules(name):
	try:
		for module_name in sorted(sys.modules.keys()):
			if module_name.startswith(name):
				del sys.modules[module_name]
		del globals()[name]
	except:
		pass


class Karaoke:
	ref_W, ref_H = 1920, 1080      # reference screen size, control drawing scale

	queue = []
	queue_json = ''
	available_songs = []
	songname_trans = {} # transliteration is used for sorting and initial letter search
	now_playing = None
	now_playing_filename = None
	now_playing_user = None
	now_playing_transpose = 0
	audio_delay = 0
	has_video = True
	has_subtitle = False
	subtitle_delay = 0
	play_speed = 1.0
	show_subtitle = True
	audio_track_index = 1
	audio_track_total = 1
	audio_track_source = "unknown"
	_audio_resume_fallback = None
	is_paused = True
	firstSongStarted = False
	switchingSong = False
	qr_code_path = None
	base_path = os.path.dirname(__file__)
	volume_offset = 0
	default_logo_path = os.path.join(base_path, "logo.jpg")
	logical_volume = None   # for normalized volume
	status_dirty = True
	_status_revision = 0
	event_dirty = threading.Event()

	def __init__(self, args):

		# override with supplied constructor args if provided
		self.__dict__.update(args.__dict__)
		self.media_paths = list(getattr(args, 'media_paths', []) or [])
		if not self.media_paths:
			self.media_paths = [args.library_root]
		self.library_root = getattr(args, 'library_root', self.media_paths[0])
		self.volume_offset = self.volume = args.volume
		self.logo_path = self.default_logo_path if args.logo_path == None else args.logo_path

		# other initializations
		self.platform = get_platform()
		self.vlcclient = None
		self.screen = None
		self.player_state = {}
		self.log_level = int(args.log_level)
		self.pending_audio_track_index = None
		self.pending_audio_track_cli_index = None
		self.state_lock = threading.RLock()
		self.playback_lock = threading.RLock()
		self.queue = []
		self.queue_json = '[]'
		self.available_songs = []
		self.songname_trans = {}
		self.event_dirty = threading.Event()
		self.full_screen = not args.windowed

		logging.basicConfig(
			format = "[%(asctime)s] %(levelname)s: %(message)s",
			datefmt = "%Y-%m-%d %H:%M:%S",
			level = self.log_level,
		)

		logging.debug(vars(args))

		self.delays = {}
		self.delays_dirty = False
		self._initial_delays_ready = threading.Event()
		self._initial_delay_settings = None
		if self.save_delays == 'auto':
			self._initial_delay_settings = (self.dft_delays_file, True)
			self.save_delays = None
		elif self.save_delays:
			self._initial_delay_settings = (self.save_delays, False)

		# Generate connection URL and QR code, retry in case pi is still starting up
		# and doesn't have an IP yet (occurs when launched from /etc/rc.local)
		end_time = int(time.time()) + 30

		if self.platform == "raspberry_pi":
			while int(time.time()) < end_time:
				addresses_str = check_output(["hostname", "-I"]).strip().decode("utf-8")
				addresses = addresses_str.split(" ")
				self.ip = addresses[0]
				if not self.is_network_connected():
					logging.debug("Couldn't get IP, retrying....")
				else:
					break
		else:
			self.ip = self.get_ip()

		logging.debug("IP address (for QR code and splash screen): " + self.ip)

		self.url = "%s://%s:%s" % (('https' if self.ssl else 'http'), self.ip, self.port)

		self.initialize_catalog()
		self.song2vol = None

		# clean up old sessions
		self.kill_player()

		self.generate_qr_code()
		self.vlcclient = vlcclient.VLCClient(port = self.vlc_port, path = self.vlc_path,
		                                     qrcode = (self.qr_code_path if self.show_overlay else None), url = self.url)

		if not self.hide_splash_screen:
			self.initialize_screen(not args.windowed)
			self.render_splash_screen()


	# Other ip-getting methods are unreliable and sometimes return 127.0.0.1
	# https://stackoverflow.com/a/28950776
	def get_ip(self):
		s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
		try:
			# doesn't even have to be reachable
			s.connect(("8.8.8.8", 1))
			IP = s.getsockname()[0]
		except Exception:
			IP = "127.0.0.1"
		finally:
			s.close()
		return IP

	def is_network_connected(self):
		return not len(self.ip) < 7

	def generate_qr_code(self):
		logging.debug("Generating URL QR code")
		qr = qrcode.QRCode(version = 1, box_size = 1, border = 4, error_correction = qrcode.constants.ERROR_CORRECT_H)
		qr.add_data(self.url)
		qr.make()
		img = qr.make_image()
		self.qr_code_path = os.path.join(self.base_path, "qrcode.png")
		img.save(self.qr_code_path)

	def get_default_display_mode(self):
		if self.platform == "raspberry_pi":
			# HACK apparently if display mode is fullscreen the vlc window will be at the bottom of pygame
			os.environ["SDL_VIDEO_CENTERED"] = "1"
			return pygame.NOFRAME
		return pygame.FULLSCREEN

	def initialize_screen(self, fullscreen=True):
		if not self.hide_splash_screen:
			logging.debug("Initializing pygame")
			pygame.init()
			pygame.display.set_caption("pikaraoke")
			pygame.mouse.set_visible(0)
			self.fonts = {}
			self.WIDTH = pygame.display.Info().current_w
			self.HEIGHT = pygame.display.Info().current_h
			logging.debug("Initializing screen mode")

			if self.platform != "raspberry_pi":
				self.toggle_full_screen(fullscreen)
			else:
				# this section is an unbelievable nasty hack - for some reason Pygame
				# needs a keyboardinterrupt to initialise in some limited circumstances
				# source: https://stackoverflow.com/questions/17035699/pygame-requires-keyboard-interrupt-to-init-display
				class Alarm(Exception):
					pass

				def alarm_handler(signum, frame):
					raise Alarm

				signal(SIGALRM, alarm_handler)
				alarm(3)
				try:
					self.toggle_full_screen(fullscreen)
					alarm(0)
				except Alarm:
					raise KeyboardInterrupt
			logging.debug("Done initializing splash screen")

	def toggle_full_screen(self, fullscreen=None):
		if not self.hide_splash_screen:
			logging.debug("Toggling fullscreen...")
			self.full_screen = not self.full_screen if fullscreen is None else fullscreen
			if self.full_screen:
				self.screen = pygame.display.set_mode([self.WIDTH, self.HEIGHT], self.get_default_display_mode())
			else:
				self.screen = pygame.display.set_mode([self.WIDTH*3//4, self.HEIGHT*3//4], pygame.RESIZABLE)
			if self.is_file_playing():
				self.play_transposed(self.now_playing_transpose)
			else:
				self.render_splash_screen()

	def normalize(self, v):
		r = self.screen.get_width()/self.ref_W
		if type(v) is list:
			return [i*r for i in v]
		elif type(v) is tuple:
			return tuple(i * r for i in v)
		return v*r

	def render_splash_screen(self):
		if self.hide_splash_screen:
			return

		# Clear the screen and start
		logging.debug("Rendering splash screen")
		self.screen.fill((0, 0, 0))
		blitY = self.ref_W*self.screen.get_height()//self.screen.get_width() - 40
		sysfont_size = 30

		# Draw logo and name
		text = self.render_font(sysfont_size * 2, getString(136), (255, 255, 255))
		if not hasattr(self, 'logo'):
			self.logo = pygame.image.load(self.logo_path)
		_, _, W, H = self.normalize(list(self.logo.get_rect()))
		W, H = W/2, H/2
		center = self.screen.get_rect().center
		self.logo1 = pygame.transform.scale(self.logo, (W, H))
		self.screen.blit(self.logo1, (center[0]-W/2, center[1]-H/2-text[1].height/2))
		self.screen.blit(text[0], (center[0]-text[1].width/2, center[1]+H/2))

		if not self.hide_ip:
			qr_size = 150
			if not hasattr(self, 'p_image'):
				self.p_image = pygame.image.load(self.qr_code_path)
			self.p_image1 = pygame.transform.scale(self.p_image, self.normalize((qr_size, qr_size)))
			self.screen.blit(self.p_image1, self.normalize((20, blitY - 125)))
			if not self.is_network_connected():
				text = self.render_font(sysfont_size, getString(48), (255, 255, 255))
				self.screen.blit(text[0], self.normalize((qr_size + 35, blitY)))
				time.sleep(10)
				logging.info("No IP found. Network/Wifi configuration required. For wifi config, try: sudo raspi-config or the desktop GUI: startx")
				self.stop()
			else:
				text = self.render_font(sysfont_size, getString(49) + self.url, (255, 255, 255))
				self.screen.blit(text[0], self.normalize((qr_size + 35, blitY)))
				if not self.firstSongStarted:
					text = self.render_font(sysfont_size, getString(51), (255, 255, 255))
					self.screen.blit(text[0], self.normalize((qr_size + 35, blitY - 120)))
					text = self.render_font(sysfont_size, getString(52), (255, 255, 255))
					self.screen.blit(text[0], self.normalize((qr_size + 35, blitY - 80)))

		blitY = 10
		if not self.has_video:
			logging.debug("Rendering current song to splash screen")
			render_next_song = self.render_font([60, 50, 40], getString(58) + (self.now_playing or ''), (255, 255, 0))
			render_next_user = self.render_font([50, 40, 30], getString(57) + (self.now_playing_user or ''), (0, 240, 0))
			self.screen.blit(render_next_song[0], (self.screen.get_width() - render_next_song[1].width - 10, self.normalize(10)))
			self.screen.blit(render_next_user[0], (self.screen.get_width() - render_next_user[1].width - 10, self.normalize(80)))
			blitY += 140

		if len(self.queue) >= 1:
			logging.debug("Rendering next song to splash screen")
			next_song = self.queue[0]["title"]
			next_user = self.queue[0]["user"]
			render_next_song = self.render_font([60, 50, 40], getString(56) + next_song, (255, 255, 0))
			render_next_user = self.render_font([50, 40, 30], getString(57) + next_user, (0, 240, 0))
			self.screen.blit(render_next_song[0], (self.screen.get_width() - render_next_song[1].width - 10, self.normalize(blitY)))
			self.screen.blit(render_next_user[0], (self.screen.get_width() - render_next_user[1].width - 10, self.normalize(blitY+70)))
		elif not self.firstSongStarted:
			header = self.render_font(sysfont_size, getString(196) + ':', (255, 255, 0))
			self.screen.blit(header[0], self.normalize((20, 20)))
			path_y = 20 + sysfont_size + 5
			for path in self.media_paths:
				path_text = self.render_font(sysfont_size, path, (255, 255, 0))
				self.screen.blit(path_text[0], self.normalize((20, path_y)))
				path_y += sysfont_size + 5
			_, catalog = self.catalog_snapshot()
			catalog_count = catalog['song_count']
			if catalog['refreshing'] or (not catalog_count and not catalog['failed_roots'] and catalog['scanned_at'] is None):
				messages = [getString(237 if catalog_count else 236), f"{getString(240)} {catalog['songs_found']:,}"]
			else:
				messages = [f"{getString(197)}: {catalog_count:,}"]
				if catalog['failed_roots'] or not catalog_count:
					messages.append(getString(238 if catalog['failed_roots'] else 241))
			for message in messages:
				text = self.render_font(sysfont_size, message, (255, 255, 0))
				self.screen.blit(text[0], self.normalize((20, path_y + 5)))
				path_y += sysfont_size + 5

	def render_font(self, sizes, text, *kargs):
		if type(sizes) != list:
			sizes = [sizes]

		# normalize font size
		sizes = [s*self.screen.get_width()/self.ref_W for s in sizes]

		# initialize fonts if not found
		for size in sizes:
			if size not in self.fonts:
				self.fonts[size] = [pygame.freetype.SysFont(pygame.freetype.get_default_font(), size)] \
						+ [pygame.freetype.Font(os.path.join(self.base_path, 'font', name), size) for name in ['arial-unicode-ms.ttf', 'unifont.ttf']]

		# find a font that contains all characters of the song title, if cannot find, then display transliteration instead
		found = None
		for ii, font in enumerate(self.fonts[size]):
			if None not in font.get_metrics(text):
				found = ii
				break
		if found is None:
			text = unidecode(text)
			found = 0

		# reshape Arabic text
		text = get_display(arabic_reshaper.reshape(text))

		# draw the font, if too wide, half the string
		width = self.screen.get_width()
		for size in sorted(sizes, reverse = True):
			font = self.fonts[size][found]
			render = font.render(text, *kargs)
			# reduce font size if text too long
			if render[1].width > width and size != min(sizes):
				continue
			while render[1].width >= width:
				text = text[:int(len(text) * min(width / render[1].width, 0.618))] + '…'
				del render
				render = font.render(text, *kargs)
			break
		return render

	def get_available_songs(self):
		logging.info("Fetching available songs in: " + ", ".join(self.media_paths))
		catalog = MediaCatalog(self.media_paths)
		with self.state_lock:
			self._publish_catalog(catalog)

	def initialize_catalog(self, cache_dir=None):
		self.catalog_cache = CatalogCache(self.media_paths, cache_dir=cache_dir)
		self.catalog_refreshing = False
		self.catalog_failures = ()
		self.catalog_songs_found = 0
		self._publish_catalog(self.catalog_cache.load() or MediaCatalog([]))

	def _publish_catalog(self, catalog):
		self.song_catalog = catalog
		self.songname_trans = catalog.sort_names
		self.available_songs = list(catalog.songs)
		self.available_song_set = catalog.song_set

	def catalog_snapshot(self):
		with self.state_lock:
			catalog = self.song_catalog
			return catalog, {
				'refreshing': self.catalog_refreshing,
				'scanned_at': catalog.scanned_at,
				'failed_roots': len(self.catalog_failures),
				'song_count': len(catalog.songs),
				'songs_found': self.catalog_songs_found if self.catalog_refreshing else len(catalog.songs),
			}

	def request_catalog_refresh(self, *, if_empty=False):
		with self.state_lock:
			if self.catalog_refreshing or (if_empty and self.song_catalog.songs):
				return
			self.catalog_refreshing = True
			self.catalog_songs_found = 0
			try:
				threading.Thread(target=self._refresh_catalog, args=(self.song_catalog,),
				                 daemon=True, name='catalog-refresh').start()
			except Exception:
				self.catalog_refreshing = False
				raise

	def _record_catalog_progress(self, songs_found):
		with self.state_lock:
			self.catalog_songs_found = songs_found

	def _refresh_catalog(self, previous):
		try:
			result = self.catalog_cache.refresh(previous, on_progress=self._record_catalog_progress)
		except Exception:
			logging.exception('Unable to refresh the song library')
			with self.state_lock:
				self.catalog_failures = self.catalog_cache.media_paths
				self.catalog_refreshing = False
			return
		with self.state_lock:
			if result.catalog is not previous:
				self._publish_catalog(result.catalog)
			self.catalog_failures = result.failures
			self.catalog_refreshing = False
		logging.info('Song library ready with %d videos (%d media folders could not be scanned)',
		             len(result.catalog.songs), len(result.failures))

	def get_all_assoc_files(self, song_path):
		song_dir = os.path.dirname(song_path)
		basename = os.path.basename(song_path)
		basestem = os.path.splitext(basename)
		return [
			os.path.join(song_dir, basename),
			os.path.join(song_dir, basestem[0] + '.cdg'),
		]

	def delete_if_exist(self, filename):
		if os.path.isfile(filename):
			try:
				os.remove(filename)
			except:
				pass

	def delete(self, song_path):
		logging.info("Deleting song: " + song_path)

		# delete all associated cdg files if exist
		for fn in self.get_all_assoc_files(song_path):
			self.delete_if_exist(fn)

		self.get_available_songs()

	def rename_if_exist(self, old_path, new_path):
		if os.path.isfile(old_path):
			try:
				shutil.move(old_path, new_path)
			except:
				pass

	def rename(self, song_path, new_basestem):
		logging.info("Renaming song: '" + song_path + "' to: " + new_basestem)
		song_dir = os.path.dirname(song_path)
		ext = os.path.splitext(song_path)
		if len(ext) < 2:
			ext += ['']
		new_basename = new_basestem + ext[1]
		new_path = os.path.join(song_dir, new_basename)

		# rename all associated cdg files if exist
		for src, tgt in zip(self.get_all_assoc_files(song_path), self.get_all_assoc_files(new_path)):
			self.rename_if_exist(src, tgt)

		# rename queue entry if inside queue
		for item in self.queue:
			if item['file'] == song_path:
				item['file'] = new_path
				item['title'] = self.filename_from_path(item['file'])
				break

		self.get_available_songs()

	def filename_from_path(self, file_path):
		return media_title(file_path)

	def kill_player(self):
		logging.debug("Killing old VLC processes")
		if self.vlcclient is not None:
			self.vlcclient.kill()

	def _playback_parameters(self, params, track_id):
		params = list(params or [])
		if self.platform != 'osx' and not self.hide_splash_screen:
			window = pygame.display.get_wm_info().get('window')
			if window:
				params += ['--drawable-hwnd' if self.platform == 'windows' else '--drawable-xid', hex(window)]
		if self.audio_delay:
			params.append(f'--audio-desync={self.audio_delay * 1000}')
		if self.subtitle_delay:
			params.append(f'--sub-delay={self.subtitle_delay * 10}')
		params.append('--sub-track=0' if self.show_subtitle else '--sub-track=-1')
		if track_id is not None:
			params.append(f'--audio-track-id={track_id}')
		if self.play_speed != 1:
			params.append(f'--rate={self.play_speed}')
		return params

	@serialized_playback
	def play_file(self, file_path, extra_params=None):
		with self.state_lock:
			self.switchingSong = True
			self._status_revision += 1
			self._audio_resume_fallback = None
			is_new_media = file_path != self.now_playing_filename
		try:
			if is_new_media:
				if getattr(self, '_initial_delay_settings', None):
					self._initial_delays_ready.wait(0.25)
				with self.state_lock:
					self.auto_save_delays()
					saved = self.get_saved_delays(file_path) if self.save_delays else {}
					self.audio_delay = saved.get('audio_delay', 0)
					self.subtitle_delay = saved.get('subtitle_delay', 0)
					self.show_subtitle = saved.get('show_subtitle', True)
			with self.state_lock:
				params = self._playback_parameters(extra_params, self.pending_audio_track_cli_index)
				if is_new_media:
					self.player_state = {}
				self.now_playing = self.filename_from_path(file_path)
				self.now_playing_filename = file_path
				self.is_paused = '--start-paused' in params
				volume = self.volume
				transpose = self.now_playing_transpose
			if self.normalize_vol:
				media_vol = self.get_mp3_volume(file_path)
				if self.logical_volume is not None:
					volume = self.logical_volume / media_vol
			else:
				media_vol = 1.0
			volume = min(max(round(float(volume)), 0), 512)
			logging.info("Playing video in VLC: %s", file_path)
			if transpose == 0:
				xml = self.vlcclient.play_file(file_path, volume, params)
			else:
				xml = self.vlcclient.play_file_transpose(file_path, transpose, volume, params)
			if not isinstance(xml, str) or not xml:
				raise vlcclient.PlaybackError("VLC did not return playback status")
			xml = self._ready_startup_audio_status(xml)
			current_track, desired_track = self.set_default_audio_track(xml)
			submitted_track = next((parameter.split('=', 1)[1] for parameter in params if parameter.startswith('--audio-track-id=')), None)
			if desired_track is not None and current_track != desired_track:
				native_tracks = self.vlcclient.get_native_audio_tracks(xml)
				if native_tracks is not None and desired_track in native_tracks[1]:
					# On VLC versions with live track information, choose the
					# accompaniment using the actual IDs from the loaded media.
					deadline = time.monotonic() + 1
					self.vlcclient.set_audio_track(desired_track, deadline=deadline)
					response = self.vlcclient.command(deadline=deadline, max_attempts=1)
					if response.status_code == 200 and self.vlcclient.get_native_audio_tracks(response.text) is not None:
						xml = response.text
						self.set_default_audio_track(xml)
				elif native_tracks is None and str(submitted_track) != str(desired_track):
					# Retain the best available default on older VLC interfaces.
					params = [parameter for parameter in params if not parameter.startswith('--audio-track-id=')]
					params.append(f'--audio-track-id={desired_track}')
					if transpose == 0:
						xml = self.vlcclient.play_file(file_path, volume, params)
					else:
						xml = self.vlcclient.play_file_transpose(file_path, transpose, volume, params)
					if not isinstance(xml, str) or not xml:
						raise vlcclient.PlaybackError("VLC did not return playback status")
					self.set_default_audio_track(xml)
			with self.state_lock:
				self.has_subtitle = "<info name='Type'>Subtitle</info>" in xml
				self.has_video = "<info name='Type'>Video</info>" in xml
				actual_volume = self.vlcclient.get_val_xml(xml, 'volume')
				try:
					self.volume = round(float(actual_volume))
				except (ValueError, TypeError):
					self.volume = volume
				self.player_state = {}
				self.media_vol = media_vol
				if self.normalize_vol:
					self.logical_volume = self.volume * media_vol
			return True
		except Exception:
			with self.state_lock:
				self.reset_now_playing()
			self.vlcclient.kill()
			raise
		finally:
			with self.state_lock:
				self.pending_audio_track_index = None
				self.pending_audio_track_cli_index = None
				self.switchingSong = False
				self.status_dirty = True
				self.event_dirty.set()


	@serialized_playback
	def play_transposed(self, semitones):
		try:
			semitones = int(semitones)
			if not -24 <= semitones <= 24:
				return False
		except (TypeError, ValueError):
			return False
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing():
				return False
			self.now_playing_transpose = semitones
		return self.reload_current_track()

	def is_file_playing(self):
		return self.vlcclient is not None and self.vlcclient.is_running()

	def is_song_in_queue(self, song_path):
		return song_path in map(lambda t: t['file'], self.queue)

	@synchronized_state
	def enqueue(self, song_path, user="Pikaraoke"):
		try:
			user = normalize_user_name(user)
		except UserNameError:
			return False
		catalog = getattr(self, 'available_song_set', self.available_songs)
		if not isinstance(song_path, str) or song_path not in catalog:
			logging.warning("Ignoring song outside the current catalog: %r", song_path)
			return False
		if self.is_song_in_queue(song_path):
			logging.info("Song is already in queue: %s", song_path)
			return False
		self.queue.append({"user": user, "file": song_path, "title": self.filename_from_path(song_path)})
		self.update_queue()
		return True


	@synchronized_state
	def queue_add_random(self, amount, user="Random"):
		try:
			user = normalize_user_name(user)
			amount = int(amount)
		except (TypeError, ValueError):
			return False
		if amount <= 0:
			return False
		queued = {song['file'] for song in self.queue}
		candidates = [song for song in self.available_songs if song not in queued]
		selected = random.sample(candidates, min(amount, len(candidates)))
		for song in selected:
			self.queue.append({"user": user, "file": song, "title": self.filename_from_path(song)})
		if selected:
			self.update_queue()
		return len(selected) == amount

	@synchronized_state
	def update_queue(self):
		self.queue_json = json.dumps(self.queue)
		self.status_dirty = True
		self.event_dirty.set()


	def queue_clear(self):
		with self.state_lock:
			playing_or_starting = self.switchingSong or self.is_file_playing()
			self.queue = []
			self.update_queue()
		return self.skip() if playing_or_starting else True


	@synchronized_state
	def queue_edit(self, song_file, action, **kwargs):
		if action == "move":
			expected_order = kwargs.get('expected_order')
			if expected_order is not None and expected_order != [item['file'] for item in self.queue]:
				return False
			try:
				src, tgt, size = (int(kwargs[name]) for name in ('src', 'tgt', 'size'))
			except (ValueError, TypeError, KeyError):
				return False
			if size != len(self.queue) or not (0 <= src < size and 0 <= tgt < size):
				logging.info("Ignoring stale or invalid queue move: %s", kwargs)
				return False
			self.queue.insert(tgt, self.queue.pop(src))
		else:
			index = next((i for i, item in enumerate(self.queue) if item['file'] == song_file), None)
			if index is None:
				return False
			if action == 'delete':
				del self.queue[index]
			elif action == 'up' and index > 0:
				self.queue.insert(index - 1, self.queue.pop(index))
			elif action == 'down' and index + 1 < len(self.queue):
				self.queue.insert(index + 1, self.queue.pop(index))
			else:
				return False
		self.update_queue()
		return True


	@serialized_playback
	def skip(self):
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing():
				return False
		self.vlcclient.stop()
		with self.state_lock:
			self.reset_now_playing()
			self.status_dirty = True
			self.event_dirty.set()
		return True


	@serialized_playback
	@synchronized_state
	def seek(self, seek_sec):
		if self.switchingSong:
			return False
		if self.is_file_playing():
			self.vlcclient.seek(seek_sec)
			self.enforce_audio_track()
			return True
		logging.warning("Tried to seek, but no file is playing!")
		return False

	def delay_key(self, filename):
		return os.path.normcase(os.path.realpath(filename))

	def get_saved_delays(self, filename):
		key = self.delay_key(filename)
		if key in self.delays:
			return dict(self.delays[key])
		return dict(self.delays.get(os.path.basename(filename), {}))

	def set_delays_dict(self, filename, key, val, dft_val=0):
		if not filename:
			return
		path_key = self.delay_key(filename)
		delays = self.get_saved_delays(filename)
		if val == dft_val:
			delays.pop(key, None)
		else:
			delays[key] = val
		# An empty entry explicitly overrides an inherited legacy basename entry.
		self.delays[path_key] = delays
		self.delays_dirty = True

	@serialized_playback
	@synchronized_state
	def set_audio_delay(self, delay):
		if self.switchingSong or not self.is_file_playing():
			return False
		try:
			value = self.audio_delay + 0.1 if delay == '+' else self.audio_delay - 0.1 if delay == '-' else 0 if delay == '' else float(delay)
			if not math.isfinite(value):
				return False
		except (TypeError, ValueError):
			return False
		self.audio_delay = value
		if self.save_delays:
			self.set_delays_dict(self.now_playing_filename, 'audio_delay', value)
		self.vlcclient.command(f'audiodelay&val={value}')
		self.status_dirty = True
		return value

	@serialized_playback
	@synchronized_state
	def set_subtitle_delay(self, delay):
		if self.switchingSong or not self.is_file_playing():
			return False
		try:
			value = self.subtitle_delay + 0.1 if delay == '+' else self.subtitle_delay - 0.1 if delay == '-' else 0 if delay == '' else float(delay)
			if not math.isfinite(value):
				return False
		except (TypeError, ValueError):
			return False
		self.subtitle_delay = value
		if self.save_delays:
			self.set_delays_dict(self.now_playing_filename, 'subtitle_delay', value)
		self.vlcclient.command(f'subdelay&val={value}')
		self.status_dirty = True
		return value

	@serialized_playback
	def toggle_subtitle(self):
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing():
				return False
			self.show_subtitle = not self.show_subtitle
			if self.save_delays:
				self.set_delays_dict(self.now_playing_filename, 'show_subtitle', self.show_subtitle, True)
		return self.reload_current_track()

	@serialized_playback
	def pause(self):
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing():
				return False
			was_paused = self.is_paused
			fallback_track = self._audio_resume_fallback if was_paused else None
			file_path = self.now_playing_filename
			generation = self.vlcclient.playback_generation
			if fallback_track is not None:
				self.switchingSong = True
				self._status_revision += 1
				self.event_dirty.set()
		try:
			original = None
			if fallback_track is not None:
				original = self._read_audio_playback(generation, time.monotonic() + 0.5)
			started_at = time.monotonic() if fallback_track is not None else None
			response = self.vlcclient.play() if was_paused else self.vlcclient.pause()
			if getattr(response, 'status_code', 200) != 200:
				return False
			with self.state_lock:
				self.is_paused = not was_paused
				self._status_revision += 1
				self.player_state['state'] = 'paused' if self.is_paused else 'playing'
				self.status_dirty = True
				self.event_dirty.set()
			if fallback_track is None:
				return True
			if original is None:
				original = self._read_audio_playback(generation, started_at + 1)
			if original is None or original.current_track not in original.track_ids:
				return True
			target_track = original.current_track
			previous_track = fallback_track if fallback_track in original.track_ids else target_track
			original = replace(original, state='playing', current_track=previous_track)
			return self._confirm_audio_switch(file_path, generation, original, target_track, started_at)
		finally:
			if fallback_track is not None:
				with self.state_lock:
					if not self.is_paused:
						self._audio_resume_fallback = None
					self.switchingSong = False
					self.event_dirty.set()

	def read_player_number(self, xml, name):
		try:
			value = float(self.vlcclient.get_val_xml(xml, name))
			return value if math.isfinite(value) else None
		except (ValueError, TypeError):
			return None

	@serialized_playback
	@synchronized_state
	def vol_up(self):
		if self.switchingSong or not self.is_file_playing():
			return False
		response = self.vlcclient.vol_up()
		value = self.read_player_number(response.text, 'volume')
		if getattr(response, 'status_code', 200) != 200 or value is None:
			return False
		self.volume = round(value)
		self.update_logical_vol()
		self.status_dirty = True
		return self.volume

	@serialized_playback
	@synchronized_state
	def vol_down(self):
		if self.switchingSong or not self.is_file_playing():
			return False
		response = self.vlcclient.vol_down()
		value = self.read_player_number(response.text, 'volume')
		if getattr(response, 'status_code', 200) != 200 or value is None:
			return False
		self.volume = round(value)
		self.update_logical_vol()
		self.status_dirty = True
		return self.volume

	@serialized_playback
	@synchronized_state
	def vol_set(self, volume):
		if self.switchingSong or not self.is_file_playing():
			return False
		try:
			volume = float(volume)
			if not math.isfinite(volume) or not 0 <= volume <= 512:
				return False
		except (TypeError, ValueError):
			return False
		response = self.vlcclient.vol_set(round(volume))
		value = self.read_player_number(response.text, 'volume')
		if getattr(response, 'status_code', 200) != 200 or value is None:
			return False
		self.volume = round(value)
		self.update_logical_vol()
		self.status_dirty = True
		return self.volume

	@serialized_playback
	@synchronized_state
	def play_speed_set(self, speed):
		if self.switchingSong or not self.is_file_playing():
			return False
		try:
			speed = float(speed)
			if not math.isfinite(speed) or not 0.25 <= speed <= 4:
				return False
		except (TypeError, ValueError):
			return False
		response = self.vlcclient.playspeed_set(speed)
		value = self.read_player_number(response.text, 'rate')
		if getattr(response, 'status_code', 200) != 200 or value is None:
			return False
		self.play_speed = value
		self.status_dirty = True
		return self.play_speed

	def _infer_audio_track_cli_index(self, desired_index):
		if not self.is_file_playing():
			return desired_index
		current_id, track_ids, _ = self.vlcclient.get_audio_track_info(file_path=self.now_playing_filename)
		return self._get_audio_track_id(track_ids, desired_index)

	def _get_audio_track_id(self, track_ids, desired_index):
		if track_ids and 1 <= desired_index <= len(track_ids):
			return track_ids[desired_index - 1]
		return desired_index

	def _get_default_audio_track_index(self, track_ids):
		if len(track_ids) >= 2:
			return 2
		return 1

	def update_audio_track_status(self, xml=None):
		with self.state_lock:
			if self.switchingSong:
				return
			if not self.is_file_playing():
				self.audio_track_index = self.audio_track_total = 1
				self.audio_track_source = 'unknown'
				return
			file_path = self.now_playing_filename
			prev_index = self.audio_track_index
			identity = self._playback_status_identity()
		current_id, track_ids, source = self.vlcclient.get_audio_track_info(xml, file_path)
		with self.state_lock:
			if source == 'stale' or self.switchingSong or identity != self._playback_status_identity():
				return
			new_total = len(track_ids) or 1
			try:
				new_index = track_ids.index(current_id) + 1
			except ValueError:
				new_index = prev_index if 1 <= prev_index <= new_total else self._get_default_audio_track_index(track_ids)
			self.audio_track_index = new_index
			self.audio_track_total = new_total
			self.audio_track_source = source or 'unknown'

	def _ready_startup_audio_status(self, xml):
		deadline = time.monotonic() + 1
		tracks = self.vlcclient.get_native_audio_tracks(xml)
		while tracks is not None and len(tracks[1]) < 2 and time.monotonic() < deadline:
			# The first status can list video before all audio tracks are available.
			if tracks[0] in tracks[1] and (self.vlcclient.get_val_xml(xml, 'state') == 'paused'
					or (self.read_player_number(xml, 'position') or 0) > 0):
				break
			time.sleep(min(0.1, max(0, deadline - time.monotonic())))
			response = self.vlcclient.command(deadline=deadline, max_attempts=1)
			if response.status_code == 200:
				available = self.vlcclient.get_native_audio_tracks(response.text)
				if available is not None:
					tracks, xml = available, response.text
		return xml

	def set_default_audio_track(self, xml=None):
		current_id, track_ids, source = self.vlcclient.get_audio_track_info(xml, self.now_playing_filename)
		with self.state_lock:
			self.audio_track_source = source or 'unknown'
			desired_index = self.pending_audio_track_index
			if desired_index is None:
				desired_index = self._get_default_audio_track_index(track_ids)
			self.audio_track_total = len(track_ids) or 1
			desired_index = min(max(desired_index, 1), self.audio_track_total)
			self.audio_track_index = track_ids.index(current_id) + 1 if current_id in track_ids else desired_index
			self.status_dirty = True
			return current_id, self._get_audio_track_id(track_ids, desired_index) if track_ids else None

	def _read_audio_playback(self, generation, deadline):
		response = self.vlcclient.command(deadline=deadline, max_attempts=1)
		if response.status_code != 200 or generation != self.vlcclient.playback_generation:
			return None
		xml = response.text
		tracks = self.vlcclient.get_native_audio_tracks(xml)
		state = self.vlcclient.get_val_xml(xml, 'state')
		if tracks is None or state not in ('paused', 'playing'):
			return None
		length = self.read_player_number(xml, 'length') or 0
		fraction = self.read_player_number(xml, 'position')
		position = self.read_player_number(xml, 'time')
		if length > 0 and fraction is not None and 0 <= fraction <= 1:
			position = length * fraction
		if position is None or position < 0:
			return None
		current_track, track_ids = tracks
		rate = self.read_player_number(xml, 'rate') or self.play_speed
		volume = self.read_player_number(xml, 'volume')
		try:
			played = int(self.vlcclient.get_val_xml(xml, 'playedabuffers'))
		except (TypeError, ValueError):
			played = -1
		return _AudioPlayback(current_track, tuple(track_ids), position, length, state,
		                      rate, volume if volume is not None and volume >= 0 else None,
		                      played if played >= 0 else None)

	def _wait_for_audio_track(self, generation, original, track_id, started_at, deadline):
		first_sample = None
		can_restore_volume = original.volume is not None
		while time.monotonic() < deadline and generation == self.vlcclient.playback_generation and self.is_file_playing():
			status = self._read_audio_playback(generation, deadline)
			now = time.monotonic()
			elapsed = now - started_at
			if status is not None and status.current_track == track_id and track_id in status.track_ids and status.state == original.state:
				if original.volume is not None and status.volume != original.volume:
					# VLC can reset the output volume when it opens the new audio device.
					if can_restore_volume and status.volume is not None:
						self.vlcclient.command(f'volume&val={round(original.volume)}', deadline=deadline, max_attempts=1)
						can_restore_volume = False
					first_sample = None
				elif original.state == 'paused':
					if abs(status.position - original.position) <= 1:
						return status
				elif (elapsed >= 0.2 and status.played_audio_buffers is not None
						and original.position - 1 <= status.position <= original.position + 1 + elapsed * original.rate):
					# Sample after selection so the previous track's last buffers cannot
					# make a silent switch look successful.
					if (first_sample is None or status.position < first_sample.position
							or status.played_audio_buffers < first_sample.played_audio_buffers):
						first_sample, first_time = status, now
					elif (now - first_time >= 0.25 and status.position - first_sample.position >= 0.08
							and status.played_audio_buffers > first_sample.played_audio_buffers):
						return status
				else:
					first_sample = None
			else:
				first_sample = None
			time.sleep(min(0.1, max(0, deadline - time.monotonic())))
		return None

	def _seek_for_audio_recovery(self, position, length, deadline):
		# Percentage seeking accepts sub-second positions in VLC's HTTP API.
		value = f'{100 * position / length:.8f}%25' if length > 0 else str(round(position))
		return self.vlcclient.command(f'seek&val={value}', deadline=deadline, max_attempts=1)

	def _reprime_audio_track(self, generation, original, track_id):
		if original.state != 'playing' or not self.is_file_playing():
			return None
		started_at = time.monotonic()
		deadline = started_at + self.audio_track_switch_timeout
		current = self._read_audio_playback(generation, min(deadline, started_at + 0.5))
		if (current is None or current.current_track != track_id or current.state != 'playing'
				or current.length <= 0 or not 0 <= current.position < current.length):
			return None
		# Seeking near the current position flushes VLC's decoders and clock.
		if self._seek_for_audio_recovery(current.position, current.length, deadline).status_code != 200:
			return None
		return self._wait_for_audio_track(generation, replace(original, position=current.position),
		                                 track_id, started_at, deadline)

	def _reopen_with_audio_track(self, file_path, original, track_id):
		started_at = time.monotonic()
		deadline = started_at + self.audio_track_reopen_timeout
		params = [f'--start-time={original.position}']
		if original.state == 'paused':
			params.append('--start-paused')
		with self.state_lock:
			params = self._playback_parameters(params, track_id)
			volume = self.volume if original.volume is None else original.volume
			transpose = self.now_playing_transpose
		try:
			if transpose:
				xml = self.vlcclient.play_file_transpose(file_path, transpose, volume, params, deadline=deadline)
			else:
				xml = self.vlcclient.play_file(file_path, volume, params, deadline=deadline)
		except vlcclient.PlaybackError as error:
			logging.warning("VLC could not reopen the song on audio track %s: %s", track_id, error)
			return None
		native_tracks = self.vlcclient.get_native_audio_tracks(xml)
		if native_tracks is not None and native_tracks[0] != track_id and track_id in native_tracks[1]:
			self.vlcclient.set_audio_track(track_id, deadline=min(deadline, time.monotonic() + 1))
		if original.state == 'paused' and original.position > 0:
			# Some VLC demuxers defer --start-time indefinitely with --start-paused.
			self._seek_for_audio_recovery(original.position, original.length, deadline)
		return self._wait_for_audio_track(self.vlcclient.playback_generation, original, track_id, started_at, deadline)

	def _record_audio_playback(self, status, previous_track):
		with self.state_lock:
			self.audio_track_index = status.track_ids.index(status.current_track) + 1
			self.audio_track_total = len(status.track_ids)
			self.audio_track_source = 'native'
			self.is_paused = status.state == 'paused'
			self.player_state.update(state=status.state, time=status.position, length=status.length, rate=status.rate)
			if self.is_paused and self._audio_resume_fallback is None:
				self._audio_resume_fallback = previous_track

	def _confirm_audio_switch(self, file_path, generation, original, track_id, started_at):
		deadline = started_at + self.audio_track_switch_timeout
		status = self._wait_for_audio_track(generation, original, track_id, started_at, deadline)
		if status is None and generation == self.vlcclient.playback_generation and original.state == 'playing':
			status = self._reprime_audio_track(generation, original, track_id)
		if status is not None:
			self._record_audio_playback(status, original.current_track)
			return True
		if generation != self.vlcclient.playback_generation:
			return False
		# A naturally completed song needs no restart.
		elapsed = time.monotonic() - started_at
		if (original.state == 'playing' and original.length > 0 and not self.is_file_playing()
				and original.position + elapsed * original.rate >= original.length - 0.25):
			return False
		logging.warning("VLC did not confirm playback on audio track %s. Reopening this song once.", track_id)
		status = self._reopen_with_audio_track(file_path, original, track_id)
		if status is not None:
			self._record_audio_playback(status, original.current_track)
			return True
		if not getattr(self, 'running', True):
			return False
		if original.current_track != track_id:
			status = self._reopen_with_audio_track(file_path, original, original.current_track)
			if status is not None:
				self._record_audio_playback(status, original.current_track)
				raise vlcclient.PlaybackError("VLC could not switch audio tracks. The previous track was restored.")
		if self.is_file_playing():
			self.vlcclient.kill()
		raise vlcclient.PlaybackError("VLC could not switch audio tracks or confirm playback on the previous track.")

	audio_track_switch_timeout = 2.5
	audio_track_reopen_timeout = 5

	@serialized_playback
	def next_audio_track(self):
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing():
				return False
			file_path = self.now_playing_filename
			generation = self.vlcclient.playback_generation
			self.switchingSong = True
			self._status_revision += 1
			self.event_dirty.set()
		try:
			read_deadline = time.monotonic() + 1
			while True:
				original = self._read_audio_playback(generation, read_deadline)
				if original is not None and original.current_track in original.track_ids:
					break
				if generation != self.vlcclient.playback_generation or not self.is_file_playing():
					return False
				remaining = read_deadline - time.monotonic()
				if remaining <= 0:
					break
				time.sleep(min(0.1, remaining))
			if original is None or original.current_track not in original.track_ids:
				raise vlcclient.PlaybackError("VLC is not reporting the active audio track. The track was not changed.")
			if len(original.track_ids) <= 1:
				return False
			if original.state == 'playing' and original.played_audio_buffers is None:
				raise vlcclient.PlaybackError('VLC is not reporting audio output. The track was not changed.')
			next_index = (original.track_ids.index(original.current_track) + 1) % len(original.track_ids)
			track_id = original.track_ids[next_index]
			switch_started = time.monotonic()
			self.vlcclient.set_audio_track(track_id, deadline=switch_started + min(self.audio_track_switch_timeout, 1))
			return self._confirm_audio_switch(file_path, generation, original, track_id, switch_started)
		finally:
			with self.state_lock:
				self.switchingSong = False
				self.status_dirty = True
				self.event_dirty.set()

	@synchronized_state
	def enforce_audio_track(self):
		if not self.is_file_playing():
			return
		if self.audio_track_total <= 1:
			return
		self.update_audio_track_status()

	@serialized_playback
	def reload_current_track(self, audio_track_index=None):
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing():
				return False
			file_path = self.now_playing_filename
			was_paused = self.is_paused
			if audio_track_index is None:
				audio_track_index = self.audio_track_index
		status_xml = self.vlcclient.command().text
		info = self.vlcclient.get_info_xml(status_xml)
		try:
			position = max(0.0, float(info.get('time') or 0))
		except (ValueError, TypeError):
			position = 0.0
		if audio_track_index and audio_track_index >= 1:
			track_id = self._infer_audio_track_cli_index(audio_track_index)
			with self.state_lock:
				self.pending_audio_track_index = audio_track_index
				self.pending_audio_track_cli_index = track_id
		params = [f'--start-time={position}']
		if was_paused:
			params.append('--start-paused')
		return self.play_file(file_path, params)

	def _playback_status_identity(self):
		return (self.now_playing_filename, getattr(self.vlcclient, 'playback_generation', None), self._status_revision)

	def get_cached_state(self):
		"""Return player state without contacting VLC or probing the media file."""
		with self.state_lock:
			state = {'volume': self.volume, 'time': 0, 'length': 0, 'audiodelay': self.audio_delay,
			         'subtitledelay': self.subtitle_delay, 'rate': self.play_speed,
			         'state': 'paused' if self.is_paused else 'playing'}
			if self.switchingSong or self.is_file_playing():
				state.update(self.player_state)
			else:
				state['state'] = 'paused'
			return state

	def get_state(self):
		with self.state_lock:
			if self.switchingSong or not self.is_file_playing() or self.vlcclient.is_transposing:
				return self.get_cached_state()
			identity = self._playback_status_identity()
		new_state = self.vlcclient.get_info_xml()
		with self.state_lock:
			if self.switchingSong or identity != self._playback_status_identity():
				return self.get_cached_state()
		self.update_audio_track_status()
		with self.state_lock:
			if not self.switchingSong and identity == self._playback_status_identity():
				self.player_state.update({key: value for key, value in new_state.items()
				                          if value is not None and (not isinstance(value, float) or math.isfinite(value))})
			return self.get_cached_state()


	@serialized_playback
	@synchronized_state
	def restart(self):
		if self.switchingSong:
			return False
		if self.is_file_playing():
			self.vlcclient.restart()
			self.is_paused = False
			return True
		else:
			logging.warning("Tried to restart, but no file is playing!")
			return False

	def stop(self):
		self.running = False

	def handle_run_loop(self):
		if self.hide_splash_screen:
			time.sleep(0.1)
			return
		for event in pygame.event.get():
			if event.type == pygame.QUIT:
				logging.warn("Window closed: Exiting pikaraoke...")
				self.running = False
			elif event.type == pygame.KEYDOWN:
				if event.key == pygame.K_ESCAPE:
					logging.warn("ESC pressed: Exiting pikaraoke...")
					self.running = False
				if event.key == pygame.K_f:
					self.toggle_full_screen()
		if not self.is_file_playing() or not self.has_video:
			self.render_splash_screen()
			pygame.display.update()
		pygame.time.wait(100)

	# Use this to reset the screen in case it loses focus
	# This seems to occur in windows after playing a video
	def pygame_reset_screen(self):
		if not self.hide_splash_screen:
			logging.debug("Resetting pygame screen...")
			pygame.display.quit()
			self.initialize_screen()
			self.render_splash_screen()

	@synchronized_state
	def reset_now_playing(self):
		self.auto_save_delays()
		self.now_playing = None
		self.now_playing_filename = None
		self.now_playing_user = None
		self.is_paused = True
		self.now_playing_transpose = 0
		self.audio_delay = 0
		self.subtitle_delay = 0
		self.show_subtitle = True
		self.has_subtitle = False
		self.has_video = True
		self.audio_track_index = 1
		self.audio_track_total = 1
		self.audio_track_source = "unknown"
		self._audio_resume_fallback = None
		self.play_speed = 1
		self.player_state = {}
		self.pending_audio_track_index = None
		self.pending_audio_track_cli_index = None

	def get_mp3_volume(self, filename):
		"""Estimate relative loudness on demand, without hashing or loading PCM."""
		try:
			if self.song2vol is None:
				self.song2vol = self.load_volume_cache()
			path_key = self.delay_key(filename)
			stat = os.stat(filename)
			cached = self.song2vol.get(path_key, {})
			if isinstance(cached, dict) and cached.get('size') == stat.st_size and cached.get('mtime_ns') == stat.st_mtime_ns:
				factor = float(cached['factor'])
				if math.isfinite(factor) and factor > 0:
					return factor
			result = subprocess.run(
				['ffmpeg', '-hide_banner', '-nostats', '-i', filename, '-t', '60', '-vn', '-sn', '-dn',
				 '-af', 'volumedetect', '-f', 'null', '-'],
				capture_output=True, text=True, timeout=45, check=True,
			)
			match = re.search(r'mean_volume:\s*(-?(?:\d+(?:\.\d+)?|inf))\s*dB', result.stderr)
			if not match:
				raise ValueError('FFmpeg returned no mean volume')
			mean_db = float(match.group(1))
			factor = min(max(10 ** ((mean_db + 18) / 20), 1 / 16), 16)
			self.song2vol[path_key] = {'factor': factor, 'size': stat.st_size, 'mtime_ns': stat.st_mtime_ns}
			try:
				self.write_json_atomic(os.path.join(self.library_root, '.mp3_volume.json.gz'), self.song2vol, compressed=True)
			except OSError as exc:
				logging.warning('Could not save loudness cache: %s', exc)
			return factor
		except (OSError, ValueError, KeyError, TypeError, OverflowError, subprocess.SubprocessError) as exc:
			logging.warning('Could not measure loudness for %s: %s', filename, exc)
			return 1.0

	def load_volume_cache(self):
		cache_path = os.path.join(self.library_root, '.mp3_volume.json.gz')
		try:
			with gzip.open(cache_path, 'rt', encoding='utf-8') as fp:
				cache = json.load(fp)
				return cache if isinstance(cache, dict) else {}
		except FileNotFoundError:
			return {}
		except Exception:
			return {}

	def update_logical_vol(self):
		if hasattr(self, 'media_vol'):
			self.logical_volume = self.volume * self.media_vol

	@serialized_playback
	def enable_vol_norm(self, enable):
		if enable and shutil.which('ffmpeg') is None:
			logging.warning('Volume normalization requires ffmpeg on PATH')
			enable = False
		with self.state_lock:
			self.normalize_vol = bool(enable)
			file_path = self.now_playing_filename
		if enable and file_path:
			factor = self.get_mp3_volume(file_path)
			with self.state_lock:
				self.media_vol = factor
				self.update_logical_vol()
		with self.state_lock:
			self.status_dirty = True
		return str(self.logical_volume)

	def load_initial_delays(self):
		pending = self._initial_delay_settings
		if pending is None:
			return
		filename, auto = pending
		delays = {}
		try:
			delays = self.read_delay_settings(filename)
		except FileNotFoundError:
			if auto:
				filename = None
		except (OSError, ValueError, SyntaxError, RecursionError) as exc:
			logging.warning('Could not load delay settings %s: %s', filename, exc)
			if auto and isinstance(exc, OSError):
				filename = None
		with self.state_lock:
			if self._initial_delay_settings is pending:
				self.save_delays = filename
				self.delays = {**delays, **self.delays}
				self._initial_delay_settings = None
		self._initial_delays_ready.set()

	def read_delay_settings(self, filename):
		with open(filename, encoding='utf-8') as stream:
			content = stream.read()
		try:
			data = json.loads(content)
		except json.JSONDecodeError:
			data = ast.literal_eval(content)
		if not isinstance(data, dict):
			raise ValueError('Delay settings must be an object')
		delays = {}
		for path, settings in data.items():
			if not isinstance(path, str) or not isinstance(settings, dict):
				continue
			valid = {}
			for key in ('audio_delay', 'subtitle_delay'):
				try:
					value = float(settings[key])
					if math.isfinite(value):
						valid[key] = value
				except (KeyError, TypeError, ValueError, OverflowError):
					pass
			if isinstance(settings.get('show_subtitle'), bool):
				valid['show_subtitle'] = settings['show_subtitle']
			delays[path] = valid
		return delays

	def init_save_delays(self):
		self.delays_dirty = False
		self.delays = {}
		try:
			self.delays = self.read_delay_settings(self.save_delays)
		except FileNotFoundError:
			self.delays_dirty = True
			self.auto_save_delays()
		except (OSError, ValueError, SyntaxError) as exc:
			logging.warning('Could not load delay settings %s: %s', self.save_delays, exc)

	@synchronized_state
	def set_save_delays(self, state):
		pending = getattr(self, '_initial_delay_settings', None)
		self._initial_delay_settings = None
		if pending:
			self._initial_delays_ready.set()
		if pending or state != bool(self.save_delays):
			if state:
				self.save_delays = self.save_delays or self.dft_delays_file
				self.init_save_delays()
			else:
				self.auto_save_delays()
				self.save_delays = None

	def write_json_atomic(self, filename, data, compressed=False):
		directory = os.path.dirname(os.path.abspath(filename))
		descriptor, temporary = tempfile.mkstemp(prefix='.ktv-settings-', dir=directory)
		os.close(descriptor)
		try:
			if compressed:
				stream = gzip.open(temporary, 'wt', encoding='utf-8')
			else:
				stream = open(temporary, 'w', encoding='utf-8')
			with stream:
				json.dump(data, stream, ensure_ascii=False, indent=1)
			os.replace(temporary, filename)
		finally:
			if os.path.exists(temporary):
				os.remove(temporary)

	def auto_save_delays(self):
		if self.save_delays and self.delays_dirty:
			try:
				self.write_json_atomic(self.save_delays, self.delays)
				self.delays_dirty = False
			except OSError as exc:
				logging.warning('Could not save delay settings %s: %s', self.save_delays, exc)

	def run(self):
		logging.info("Starting PiKaraoke!")
		self.running = True
		try:
			while self.running:
				try:
					with self.state_lock:
						transitioning = self.switchingSong
						playing = self.is_file_playing()
						if not transitioning and not playing and self.now_playing is not None:
							self.reset_now_playing()
						start_next = bool(self.queue) and not transitioning and not playing
					if start_next:
						self.render_splash_screen()
						deadline = time.monotonic() + self.splash_delay
						while self.running and time.monotonic() < deadline:
							self.handle_run_loop()
						if not self.running:
							break
						with self.state_lock:
							head = self.queue.pop(0) if self.queue else None
							self.update_queue()
						if head is None:
							continue
						try:
							started = self.play_file(head['file'])
						except Exception:
							logging.exception('Skipping song after playback failure: %s', head['file'])
							continue
						if not started:
							with self.state_lock:
								self.queue.insert(0, head)
								self.update_queue()
							self.handle_run_loop()
							continue
						if started:
							with self.state_lock:
								self.firstSongStarted = True
								self.now_playing_user = head['user']
								self.update_queue()
					self.handle_run_loop()
				except KeyboardInterrupt:
					self.running = False
		finally:
			if self.vlcclient is not None:
				try:
					self.vlcclient.stop()
				finally:
					self.vlcclient.kill()
			self.auto_save_delays()
