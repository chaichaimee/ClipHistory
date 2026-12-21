# clip.py

import wx
import os
import re
import json
import ui
import api
import core
import gui
import addonHandler
import globalVars
import time
import ctypes
import threading
import shutil
import speech
import controlTypes
import textInfos
import winUser

from . import clipboard_utils
from . import textCounter
from logHandler import log

addonHandler.initTranslation()

MAX_HISTORY_ITEMS = 500
SAVE_DEBOUNCE_MS = 500
COMPARE_CHUNK_BYTES = 64 * 1024
SEARCH_FILTER_DELAY_MS = 120
SEARCH_COUNT_DELAY_MS = 600
PASTE_DELAY_MS = 50
PASTE_FOCUS_RETRY_LIMIT = 20
PASTE_REFOCUS_ATTEMPT_INTERVAL = 3
RENAME_EDIT_RETRY_LIMIT = 20
PASTE_UNMUTE_DELAY_MS = 700
PASTE_MUTE_FAILSAFE_MS = 4000
PASTE_ANNOUNCE_MAX_CHARS = 100
LIST_TEXT_MAX_CHARS = 200
CONTROL_CHARS_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")
ES_READONLY = 0x0800
SW_RESTORE = 9
GA_ROOT = 2
MODIFIER_VIRTUAL_KEYS = (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5)


def _release_modifier_keys():
	user32 = ctypes.windll.user32
	KEYEVENTF_KEYUP = 0x0002
	for virtualKey in MODIFIER_VIRTUAL_KEYS:
		user32.keybd_event(virtualKey, 0, KEYEVENTF_KEYUP, 0)


def _nvda_focus_is_stale(focusObj, dialogWindow):
	try:
		focusWindow = focusObj.windowHandle
	except Exception:
		return True
	if not focusWindow:
		return True
	rootWindow = ctypes.windll.user32.GetAncestor(focusWindow, GA_ROOT)
	return (not rootWindow) or rootWindow == dialogWindow


def _describeFocus(focusObj):
	try:
		return (
			f"role={focusObj.role!r}, states={focusObj.states!r}, "
			f"windowClassName={focusObj.windowClassName!r}, processID={focusObj.processID!r}"
		)
	except Exception as e:
		return f"unavailable ({e})"


def _focus_accepts_paste():
	focusObj = api.getFocusObject()
	if not focusObj:
		return False
	states = focusObj.states
	if controlTypes.State.READONLY in states:
		return False
	if focusObj.role in (controlTypes.Role.EDITABLETEXT, controlTypes.Role.DOCUMENT, controlTypes.Role.TERMINAL):
		return True
	if controlTypes.State.EDITABLE not in states:
		return False
	try:
		focusObj.makeTextInfo(textInfos.POSITION_CARET)
	except Exception:
		return False
	return True


_muteState = {"previous": None, "generation": 0}


def _mute_speech():
	if _muteState["previous"] is not None:
		return
	try:
		currentMode = speech.getState().speechMode
		if currentMode == speech.SpeechMode.talk:
			speech.setSpeechMode(speech.SpeechMode.off)
			_muteState["previous"] = currentMode
			_muteState["generation"] += 1
	except Exception as e:
		log.debug(f"Could not mute speech: {e}")


def _unmute_speech():
	previousMode = _muteState["previous"]
	if previousMode is None:
		return
	_muteState["previous"] = None
	try:
		speech.setSpeechMode(previousMode)
	except Exception as e:
		log.warning(f"Could not restore speech mode: {e}")


def _failsafe_unmute(generation):
	if _muteState["generation"] == generation:
		_unmute_speech()


def _finish_paste(announcement):
	_unmute_speech()
	if announcement:
		ui.message(announcement)


def _paste_announcement_text(item):
	name = CONTROL_CHARS_RE.sub("", item.get("display_name") or "").strip()
	if not name:
		for line in CONTROL_CHARS_RE.sub("", item.get("text") or "").splitlines():
			if line.strip():
				name = line.strip()
				break
	return name[:PASTE_ANNOUNCE_MAX_CHARS]


def _force_foreground(hwnd):
	user32 = ctypes.windll.user32
	if user32.IsIconic(hwnd):
		user32.ShowWindow(hwnd, SW_RESTORE)
	foregroundWindow = winUser.getForegroundWindow()
	currentThread = ctypes.windll.kernel32.GetCurrentThreadId()
	foregroundThread = winUser.getWindowThreadProcessID(foregroundWindow)[1] if foregroundWindow else 0
	attached = False
	if foregroundThread and foregroundThread != currentThread:
		attached = bool(user32.AttachThreadInput(currentThread, foregroundThread, True))
	try:
		user32.BringWindowToTop(hwnd)
		result = user32.SetForegroundWindow(hwnd)
	finally:
		if attached:
			user32.AttachThreadInput(currentThread, foregroundThread, False)
	return bool(result)


def _native_focus_class(foregroundWindow):
	try:
		threadID = winUser.getWindowThreadProcessID(foregroundWindow)[1]
		focusWindow = winUser.getGUIThreadInfo(threadID).hwndFocus
		if not focusWindow:
			return "", 0
		return winUser.getClassName(focusWindow), winUser.getWindowStyle(focusWindow)
	except Exception as e:
		log.debug(f"Native focus lookup failed: {e}")
		return "", 0


def _native_focus_accepts_paste(foregroundWindow):
	className, style = _native_focus_class(foregroundWindow)
	lowered = className.lower()
	if lowered == "edit":
		return not (style & ES_READONLY)
	return "richedit" in lowered or lowered.startswith("scintilla")


def _paste_into_previous_window(
	targetWindow, retriesLeft, expectedAccepts=False, reopenRename=False, announcement="", dialogWindow=0
):
	foregroundWindow = winUser.getForegroundWindow()
	targetValid = bool(targetWindow) and winUser.isWindow(targetWindow)
	ownForeground = (not foregroundWindow) or foregroundWindow == dialogWindow
	if targetValid and foregroundWindow != targetWindow and retriesLeft % PASTE_REFOCUS_ATTEMPT_INTERVAL == 0:
		try:
			forced = _force_foreground(targetWindow)
			log.debug(f"Foreground restore attempted, result={forced}, target={targetWindow}, current={foregroundWindow}")
		except Exception as e:
			log.debug(f"Foreground restore failed: {e}")
		foregroundWindow = winUser.getForegroundWindow()
		ownForeground = (not foregroundWindow) or foregroundWindow == dialogWindow
	focusObj = api.getFocusObject()
	nvdaFocusStale = _nvda_focus_is_stale(focusObj, dialogWindow)
	foregroundIsTarget = (not targetValid) or foregroundWindow == targetWindow
	accepts = False
	if not ownForeground and foregroundIsTarget:
		accepts = (
			_native_focus_accepts_paste(foregroundWindow)
			or (not nvdaFocusStale and _focus_accepts_paste())
			or (expectedAccepts and targetValid and foregroundWindow == targetWindow)
		)
	if not accepts and retriesLeft > 0:
		core.callLater(PASTE_DELAY_MS, _paste_into_previous_window, targetWindow, retriesLeft - 1, expectedAccepts, reopenRename, announcement, dialogWindow)
		return
	speech.cancelSpeech()
	if not accepts:
		nativeClass, _style = _native_focus_class(foregroundWindow) if foregroundWindow else ("", 0)
		log.debug(
			f"Paste refused, foreground={foregroundWindow}, target={targetWindow}, "
			f"ownForeground={ownForeground}, nativeFocusClass={nativeClass!r}, "
			f"nvdaFocusStale={nvdaFocusStale}, expectedAccepts={expectedAccepts}, nvdaFocus: {_describeFocus(focusObj)}"
		)
		_unmute_speech()
		ui.message(_("Cannot paste here. The item is on the clipboard"))
		return
	if (
		reopenRename
		and _native_focus_class(foregroundWindow)[0].lower() != "edit"
	):
		_release_modifier_keys()
		try:
			from keyboardHandler import KeyboardInputGesture
			KeyboardInputGesture.fromName("f2").send()
			log.debug("F2 sent to reopen the rename edit before pasting")
			core.callLater(PASTE_DELAY_MS, _paste_after_rename_edit, foregroundWindow, RENAME_EDIT_RETRY_LIMIT, announcement)
			return
		except Exception as e:
			log.warning(f"Could not reopen the rename edit: {e}")
	_send_paste_keystroke(announcement)


def _paste_after_rename_edit(foregroundWindow, retriesLeft, announcement=""):
	className = _native_focus_class(foregroundWindow)[0]
	focusObj = api.getFocusObject()
	nvdaEditReady = not _nvda_focus_is_stale(focusObj, 0) and _focus_accepts_paste()
	if className.lower() != "edit" and not nvdaEditReady and retriesLeft > 0:
		core.callLater(PASTE_DELAY_MS, _paste_after_rename_edit, foregroundWindow, retriesLeft - 1, announcement)
		return
	log.debug(f"Rename edit state before paste: nativeClass={className!r}, nvdaEditReady={nvdaEditReady}, retriesLeft={retriesLeft}")
	_send_paste_keystroke(announcement)


def _send_paste_keystroke(announcement=""):
	_release_modifier_keys()
	try:
		from keyboardHandler import KeyboardInputGesture
		gesture = KeyboardInputGesture.fromName("control+v")
		gesture.send()
		log.debug("Ctrl+V sent via KeyboardInputGesture")
	except Exception as e:
		log.warning(f"KeyboardInputGesture failed: {e}, using fallback")
		user32 = ctypes.windll.user32
		VK_CONTROL = 0x11
		VK_V = 0x56
		KEYEVENTF_KEYUP = 0x0002
		user32.keybd_event(VK_CONTROL, 0, 0, 0)
		user32.keybd_event(VK_V, 0, 0, 0)
		user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
		user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
	core.callLater(PASTE_UNMUTE_DELAY_MS, _finish_paste, announcement)


def _files_identical(first_path, second_path):
	if os.path.getsize(first_path) != os.path.getsize(second_path):
		return False
	with open(first_path, "rb") as first, open(second_path, "rb") as second:
		while True:
			first_chunk = first.read(COMPARE_CHUNK_BYTES)
			if first_chunk != second.read(COMPARE_CHUNK_BYTES):
				return False
			if not first_chunk:
				return True


class ClipHistoryManager:
	_is_saving = False
	_save_timer = None

	def __init__(self):
		self.data_path = self._get_data_path()
		self.settings_path = self._get_settings_path()
		self.enter_loads_only = False
		self.show_pin_mark = True
		self.count_mode = textCounter.DEFAULT_COUNT_MODE
		self._load_settings()
		self.items = []
		self._items_lock = threading.RLock()
		self._load_async()

	def _get_addon_dir(self):
		return os.path.join(globalVars.appArgs.configPath, "ChaiChaimee", "ClipHistory")

	def _get_data_path(self):
		addon_dir = self._get_addon_dir()
		os.makedirs(addon_dir, exist_ok=True)
		data_path = os.path.join(addon_dir, "ClipHistory.json")
		self._migrate_legacy_history(data_path)
		return data_path

	def _migrate_legacy_history(self, data_path):
		legacy_path = os.path.join(os.path.dirname(self._get_addon_dir()), "ClipHistory.json")
		if not os.path.isfile(legacy_path):
			return
		temp_path = f"{data_path}.migrate.tmp"
		try:
			if os.path.exists(data_path):
				if _files_identical(legacy_path, data_path):
					os.remove(legacy_path)
					log.info("Legacy history file matched the new one and was removed")
				else:
					log.warning("Legacy history file differs from the new one; both kept")
				return
			shutil.copyfile(legacy_path, temp_path)
			if not _files_identical(legacy_path, temp_path):
				raise OSError("copy verification failed")
			os.replace(temp_path, data_path)
			os.remove(legacy_path)
			log.info(f"Moved history from {legacy_path} to {data_path}")
		except OSError as e:
			log.error(f"History migration failed, legacy file kept: {e}")
			if os.path.exists(temp_path):
				try:
					os.remove(temp_path)
				except OSError:
					log.warning("Could not remove temporary migration file")

	def _get_settings_path(self):
		return os.path.join(self._get_addon_dir(), "settings.json")

	def _load_settings(self):
		try:
			if not os.path.exists(self.settings_path):
				return
			with open(self.settings_path, "r", encoding="utf-8") as f:
				loaded = json.load(f)
			if isinstance(loaded, dict):
				self.enter_loads_only = loaded.get("enterLoadsOnly") is True
				self.show_pin_mark = loaded.get("showPinMark") is not False
				savedMode = loaded.get("countMode")
				if savedMode in textCounter.COUNT_MODES:
					self.count_mode = savedMode
		except (OSError, ValueError) as e:
			log.warning(f"Failed to load settings: {e}")

	def set_enter_loads_only(self, value):
		self.enter_loads_only = bool(value)
		self._save_settings()

	def set_show_pin_mark(self, value):
		self.show_pin_mark = bool(value)
		self._save_settings()

	def set_count_mode(self, mode):
		if mode not in textCounter.COUNT_MODES:
			return
		self.count_mode = mode
		self._save_settings()

	def _save_settings(self):
		temp_path = f"{self.settings_path}.tmp"
		try:
			os.makedirs(os.path.dirname(self.settings_path), exist_ok=True)
			with open(temp_path, "w", encoding="utf-8") as f:
				json.dump(
					{
						"enterLoadsOnly": self.enter_loads_only,
						"showPinMark": self.show_pin_mark,
						"countMode": self.count_mode
					},
					f,
					indent=2
				)
				f.flush()
				os.fsync(f.fileno())
			os.replace(temp_path, self.settings_path)
		except OSError as e:
			log.error(f"Failed to save settings: {e}")

	def _load_async(self):
		def _do_load():
			try:
				if not os.path.exists(self.data_path):
					return
				file_size = os.path.getsize(self.data_path)
				if file_size > 1024 * 1024:
					log.warning(f"Large history file ({file_size} bytes), loading may be slow")
				with open(self.data_path, "r", encoding="utf-8") as f:
					loaded = json.load(f)

				if not isinstance(loaded, list):
					return

				loaded_items = []
				for entry in loaded:
					if isinstance(entry, str):
						loaded_items.append({"text": entry, "pinned": False, "html": None, "display_name": None})
					elif isinstance(entry, dict):
						item = {
							"text": entry.get("text", ""),
							"pinned": entry.get("pinned", False),
							"html": entry.get("html"),
							"display_name": entry.get("display_name")
						}
						if item["text"]:
							loaded_items.append(item)

				# Merge rather than overwrite: clipboard items captured on the
				# main thread while this background load was still running
				# must not be discarded. Anything already present in
				# self.items (inserted at index 0 by add_item) is kept in
				# front, followed by the items loaded from disk, skipping
				# duplicates by text.
				with self._items_lock:
					existing_texts = {item["text"] for item in self.items}
					merged = list(self.items)
					for item in loaded_items:
						if item["text"] not in existing_texts:
							merged.append(item)
							existing_texts.add(item["text"])
					self.items = merged
			except Exception as e:
				log.error(f"Failed to load: {e}")

		threading.Thread(target=_do_load, daemon=True).start()

	def _truncate_if_needed(self):
		if len(self.items) > MAX_HISTORY_ITEMS:
			non_pinned = [i for i in self.items if not i.get("pinned", False)]
			if len(non_pinned) > MAX_HISTORY_ITEMS // 2:
				excess = len(self.items) - MAX_HISTORY_ITEMS
				removed = 0
				new_items = []
				for item in self.items:
					if removed >= excess:
						new_items.append(item)
					elif not item.get("pinned", False):
						removed += 1
					else:
						new_items.append(item)
				self.items = new_items
				log.info(f"Truncated history to {len(self.items)} items")

	def save(self, immediate=False):
		if ClipHistoryManager._save_timer and ClipHistoryManager._save_timer.IsRunning():
			ClipHistoryManager._save_timer.Stop()

		if immediate:
			self._perform_save()
		else:
			ClipHistoryManager._save_timer = wx.CallLater(SAVE_DEBOUNCE_MS, self._perform_save)

	def _perform_save(self):
		if ClipHistoryManager._is_saving:
			log.debug("Save already in progress, skipping")
			return
		ClipHistoryManager._is_saving = True
		try:
			with self._items_lock:
				items_snapshot = list(self.items)
			unique_suffix = int(time.time() * 1000)
			temp_path = f"{self.data_path}.{unique_suffix}.tmp"
			with open(temp_path, "w", encoding="utf-8") as f:
				json.dump(items_snapshot, f, ensure_ascii=False, indent=2)
			os.replace(temp_path, self.data_path)
		except Exception as e:
			log.error(f"Async save failed: {e}")
		finally:
			ClipHistoryManager._is_saving = False

	def add_item(self, data):
		if not data or not data.get('text'):
			return
		text = data['text']
		html = data.get('html')

		with self._items_lock:
			for i, item in enumerate(self.items):
				if item["text"] == text:
					pinned = item["pinned"]
					display_name = item.get("display_name")
					del self.items[i]
					self.items.insert(0, {"text": text, "pinned": pinned, "html": html, "display_name": display_name})
					self._truncate_if_needed()
					break
			else:
				self.items.insert(0, {"text": text, "pinned": False, "html": html, "display_name": None})
				self._truncate_if_needed()
		self.save()

	def remove_item(self, index):
		with self._items_lock:
			if not (0 <= index < len(self.items)):
				return
			del self.items[index]
		self.save()

	def edit_item(self, index, new_text, new_display_name=None):
		with self._items_lock:
			if not (0 <= index < len(self.items) and new_text):
				return
			self.items[index]["text"] = new_text
			self.items[index]["html"] = None
			if new_display_name is not None:
				self.items[index]["display_name"] = new_display_name if new_display_name.strip() else None
		self.save()

	def toggle_pin(self, index):
		with self._items_lock:
			if not (0 <= index < len(self.items)):
				return
			self.items[index]["pinned"] = not self.items[index]["pinned"]
		self.save()

	def move_up(self, index):
		with self._items_lock:
			if not (0 < index < len(self.items)):
				return
			self.items[index], self.items[index - 1] = self.items[index - 1], self.items[index]
		self.save()

	def move_down(self, index):
		with self._items_lock:
			if not (0 <= index < len(self.items) - 1):
				return
			self.items[index], self.items[index + 1] = self.items[index + 1], self.items[index]
		self.save()

	def move_to_top(self, index):
		with self._items_lock:
			if index <= 0 or index >= len(self.items):
				return
			item = self.items.pop(index)
			self.items.insert(0, item)
		self.save()

	def clear_all(self):
		with self._items_lock:
			self.items.clear()
		self.save(immediate=True)

	def clear_non_pinned(self):
		with self._items_lock:
			self.items = [item for item in self.items if item.get("pinned", False)]
		self.save(immediate=True)


class EditTextDialog(wx.Dialog):
	def __init__(self, parent, title, initial_text, is_pinned=False, current_display_name=None):
		super().__init__(parent, title=title, size=(650, 500),
						 style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER)
		self.initial_text = initial_text
		self.is_pinned = is_pinned
		self.current_display_name = current_display_name
		self.result_text = None
		self.result_display_name = None
		self.init_ui()
		self.CentreOnParent()

	def init_ui(self):
		panel = wx.Panel(self)
		sizer = wx.BoxSizer(wx.VERTICAL)

		self.display_name_ctrl = None
		# Fixed: If pinned, always show the display name field.
		if self.is_pinned:
			display_label = wx.StaticText(panel, label=_("Display name (optional):"))
			sizer.Add(display_label, 0, wx.ALL | wx.ALIGN_LEFT, 5)
			self.display_name_ctrl = wx.TextCtrl(panel)
			# If you have the original name to be displayed in the box
			if self.current_display_name:
				self.display_name_ctrl.SetValue(self.current_display_name)
			sizer.Add(self.display_name_ctrl, 0, wx.EXPAND | wx.ALL, 5)

		text_label = wx.StaticText(panel, label=_("Text content:"))
		sizer.Add(text_label, 0, wx.ALL | wx.ALIGN_LEFT, 5)

		self.text_ctrl = wx.TextCtrl(panel, value=self.initial_text,
									 style=wx.TE_MULTILINE | wx.TE_PROCESS_ENTER)
		self.text_ctrl.Bind(wx.EVT_SET_FOCUS, self.on_focus)
		sizer.Add(self.text_ctrl, 1, wx.EXPAND | wx.ALL, 5)

		btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
		ok_btn = wx.Button(panel, wx.ID_OK, label=_("&OK"))
		cancel_btn = wx.Button(panel, wx.ID_CANCEL, label=_("&Cancel"))
		btn_sizer.Add(ok_btn, 0, wx.ALL, 5)
		btn_sizer.Add(cancel_btn, 0, wx.ALL, 5)
		sizer.Add(btn_sizer, 0, wx.ALIGN_RIGHT | wx.ALL, 5)

		panel.SetSizer(sizer)

		self.Bind(wx.EVT_BUTTON, self.on_ok, id=wx.ID_OK)
		self.Bind(wx.EVT_BUTTON, self.on_cancel, id=wx.ID_CANCEL)

	def on_focus(self, event):
		wx.CallAfter(self.text_ctrl.SelectAll)
		event.Skip()

	def on_ok(self, event):
		self.result_text = self.text_ctrl.GetValue()
		if self.display_name_ctrl:
			self.result_display_name = self.display_name_ctrl.GetValue()
		else:
			self.result_display_name = None
		self.EndModal(wx.ID_OK)

	def on_cancel(self, event):
		self.result_text = None
		self.result_display_name = None
		self.EndModal(wx.ID_CANCEL)


class ClipHistoryDialog(wx.Dialog):
	def __init__(self, parent, manager, plugin):
		super().__init__(parent, title=_("Clip History"), size=(600, 400),
						 style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER | wx.STAY_ON_TOP)
		self.manager = manager
		self.plugin = plugin
		self._fold_cache = {}
		self._word_count_cache = {}
		self._filter_timer = None
		self._count_timer = None
		self._last_announced_count = None
		self._closing = False
		self.init_ui()
		self.update_list()
		self.Centre()
		self.Bind(wx.EVT_CLOSE, self.on_close)
		self.Bind(wx.EVT_CHAR_HOOK, self.on_char)
		self.Bind(wx.EVT_SHOW, self.on_show)

	def init_ui(self):
		panel = wx.Panel(self)
		sizer = wx.BoxSizer(wx.VERTICAL)

		search_label = wx.StaticText(panel, label=_("&Search:"))
		sizer.Add(search_label, 0, wx.LEFT | wx.RIGHT | wx.TOP, 5)
		self.search_ctrl = wx.TextCtrl(panel, style=wx.TE_PROCESS_ENTER)
		self.search_ctrl.Bind(wx.EVT_TEXT, self.on_search_text)
		self.search_ctrl.Bind(wx.EVT_TEXT_ENTER, self.on_search_enter)
		sizer.Add(self.search_ctrl, 0, wx.EXPAND | wx.ALL, 5)

		self.list_ctrl = wx.ListCtrl(panel, style=wx.LC_REPORT | wx.LC_SINGLE_SEL)
		self.list_ctrl.InsertColumn(0, _("Text"), width=550)
		sizer.Add(self.list_ctrl, 1, wx.EXPAND | wx.ALL, 5)

		self.pin_mark_chk = wx.CheckBox(panel, label=_("Show pi&n mark"))
		self.pin_mark_chk.SetValue(self.manager.show_pin_mark)
		self.pin_mark_chk.Bind(wx.EVT_CHECKBOX, self.on_toggle_pin_mark)
		sizer.Add(self.pin_mark_chk, 0, wx.ALL, 5)

		self.enter_loads_chk = wx.CheckBox(panel, label=_("Enter key loads clipboard without pasting"))
		self.enter_loads_chk.SetValue(self.manager.enter_loads_only)
		self.enter_loads_chk.Bind(wx.EVT_CHECKBOX, self.on_toggle_enter_loads)
		sizer.Add(self.enter_loads_chk, 0, wx.ALL, 5)

		count_sizer = wx.BoxSizer(wx.HORIZONTAL)
		count_label = wx.StaticText(panel, label=_("Count &display:"))
		self.count_mode_choices = (
			(textCounter.COUNT_MODE_CHARACTER, _("Character")),
			(textCounter.COUNT_MODE_WORD, _("Word")),
			(textCounter.COUNT_MODE_NONE, _("None")),
		)
		self.count_mode_combo = wx.ComboBox(
			panel,
			choices=[label for mode, label in self.count_mode_choices],
			style=wx.CB_READONLY
		)
		currentModeIndex = next(
			(i for i, (mode, label) in enumerate(self.count_mode_choices) if mode == self.manager.count_mode),
			0
		)
		self.count_mode_combo.SetSelection(currentModeIndex)
		self.count_mode_combo.Bind(wx.EVT_COMBOBOX, self.on_count_mode_changed)
		count_sizer.Add(count_label, 0, wx.ALIGN_CENTER_VERTICAL | wx.RIGHT, 5)
		count_sizer.Add(self.count_mode_combo, 0)
		sizer.Add(count_sizer, 0, wx.ALL, 5)

		btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
		self.paste_btn = wx.Button(panel, label=_("&Paste"))
		self.paste_btn.Bind(wx.EVT_BUTTON, self.on_paste)
		self.close_btn = wx.Button(panel, wx.ID_CANCEL, label=_("&Close"))
		btn_sizer.Add(self.paste_btn, 0, wx.ALL, 5)
		btn_sizer.Add(self.close_btn, 0, wx.ALL, 5)
		sizer.Add(btn_sizer, 0, wx.ALIGN_RIGHT | wx.ALL, 5)

		panel.SetSizer(sizer)

		self.list_ctrl.Bind(wx.EVT_LIST_ITEM_RIGHT_CLICK, self.on_context_menu)
		self.list_ctrl.Bind(wx.EVT_CONTEXT_MENU, self.on_context_menu)
		self.list_ctrl.Bind(wx.EVT_LIST_ITEM_ACTIVATED, self.on_activate)

	def _folded(self, text):
		folded = self._fold_cache.get(text)
		if folded is None:
			folded = text.casefold()
			self._fold_cache[text] = folded
		return folded

	def _item_matches(self, item, folded_query):
		if folded_query in self._folded(item["text"]):
			return True
		if item.get("pinned") and item.get("display_name"):
			return folded_query in item["display_name"].casefold()
		return False

	def _named_item_text(self, display_name, text):
		mode = self.manager.count_mode
		if mode == textCounter.COUNT_MODE_NONE:
			return display_name
		if mode == textCounter.COUNT_MODE_WORD:
			wordCount = self._word_count_cache.get(text)
			if wordCount is None:
				wordCount = textCounter.countWords(text)
				self._word_count_cache[text] = wordCount
			countLabel = ngettext("{count} word", "{count} words", wordCount)
			return f"{display_name} {countLabel.format(count=wordCount)}"
		characterCount = textCounter.countCharacters(text)
		countLabel = ngettext("{count} character", "{count} characters", characterCount)
		return f"{display_name} {countLabel.format(count=characterCount)}"

	def _is_filtering(self):
		return bool(self.search_ctrl.GetValue().strip())

	def update_list(self, keep_selection=True):
		selected_data_idx = self.get_selected_index() if keep_selection else None
		query = self.search_ctrl.GetValue()
		folded_query = query.casefold() if query.strip() else ""
		self.list_ctrl.DeleteAllItems()
		for idx, item in enumerate(list(self.manager.items)):
			if folded_query and not self._item_matches(item, folded_query):
				continue
			if item.get("pinned") and item.get("display_name"):
				display_name = item["display_name"]
				display_text = self._named_item_text(display_name, item["text"])
			else:
				display_text = item['text']
			cleanedText = CONTROL_CHARS_RE.sub("", display_text)
			if cleanedText != display_text:
				log.debug(f"Removed control characters from the list text of item {idx}")
			display_text = cleanedText
			if len(display_text) > LIST_TEXT_MAX_CHARS:
				display_text = display_text[:LIST_TEXT_MAX_CHARS] + "..."
			if item.get("pinned") and self.manager.show_pin_mark:
				display_text = f"{display_text}, {_('pin')}"

			list_idx = self.list_ctrl.InsertItem(self.list_ctrl.GetItemCount(), display_text)
			self.list_ctrl.SetItemData(list_idx, idx)

		restored = False
		if selected_data_idx is not None:
			for pos in range(self.list_ctrl.GetItemCount()):
				if self.list_ctrl.GetItemData(pos) == selected_data_idx:
					self.list_ctrl.Select(pos)
					self.list_ctrl.Focus(pos)
					self.list_ctrl.EnsureVisible(pos)
					restored = True
					break
		if not restored and self.list_ctrl.GetItemCount() > 0:
			self.list_ctrl.Select(0)
			self.list_ctrl.Focus(0)
		return self.list_ctrl.GetItemCount()

	def _stop_search_timers(self):
		if self._filter_timer is not None:
			self._filter_timer.Stop()
			self._filter_timer = None
		if self._count_timer is not None:
			self._count_timer.Stop()
			self._count_timer = None

	def _apply_search(self):
		self._filter_timer = None
		if self._closing:
			return
		self.update_list(keep_selection=False)

	def _flush_search(self):
		if self._filter_timer is None:
			return
		self._filter_timer.Stop()
		self._apply_search()

	def _count_message(self, count):
		if count == 0:
			return _("No matches")
		if count == 1:
			return _("1 match")
		return _("{count} matches").format(count=count)

	def _announce_count(self):
		self._count_timer = None
		if self._closing or not self._is_filtering():
			return
		self._flush_search()
		count = self.list_ctrl.GetItemCount()
		if count == self._last_announced_count:
			return
		self._last_announced_count = count
		ui.message(self._count_message(count))

	def on_search_text(self, event):
		event.Skip()
		if self._closing:
			return
		if self._filter_timer is not None:
			self._filter_timer.Stop()
		self._filter_timer = wx.CallLater(SEARCH_FILTER_DELAY_MS, self._apply_search)
		if self._count_timer is not None:
			self._count_timer.Stop()
			self._count_timer = None
		if not self._is_filtering():
			self._last_announced_count = None
			return
		self._count_timer = wx.CallLater(SEARCH_COUNT_DELAY_MS, self._announce_count)

	def on_search_enter(self, event):
		self._stop_search_timers()
		self.update_list(keep_selection=False)
		if self.list_ctrl.GetItemCount() == 0:
			self._last_announced_count = 0
			ui.message(_("No matches"))
			return
		self.on_activate(event)

	def clear_search(self):
		self._stop_search_timers()
		self._last_announced_count = None
		self.search_ctrl.ChangeValue("")
		self.update_list()
		self.list_ctrl.SetFocus()
		core.callLater(150, ui.message, _("Full list"))

	def on_show(self, event):
		if event.IsShown():
			self.list_ctrl.SetFocus()
			wx.CallAfter(self._focus_first_item)
		event.Skip()

	def _focus_first_item(self):
		if self.list_ctrl.GetItemCount() > 0:
			self.list_ctrl.SetFocus()
			self.list_ctrl.Select(0)
			self.list_ctrl.Focus(0)

	def get_selected_index(self):
		selected = self.list_ctrl.GetFirstSelected()
		if selected == -1:
			return None
		return self.list_ctrl.GetItemData(selected)

	def _restore_selection(self, idx):
		if 0 <= idx < self.list_ctrl.GetItemCount():
			self.list_ctrl.Select(idx)
			self.list_ctrl.Focus(idx)
			self.list_ctrl.EnsureVisible(idx)

	def _select_data_index(self, dataIdx):
		for pos in range(self.list_ctrl.GetItemCount()):
			if self.list_ctrl.GetItemData(pos) == dataIdx:
				self._restore_selection(pos)
				return

	def _put_selected_on_clipboard(self):
		idx = self.get_selected_index()
		if idx is None:
			return None

		if idx != 0:
			self.manager.move_to_top(idx)
			self.update_list()
			self.list_ctrl.Select(0)
			idx = 0

		item = self.manager.items[idx]
		text = item["text"]
		html = item.get("html")

		self.plugin.suppress_clipboard_next()
		self.plugin.last_clipboard_text = text
		return clipboard_utils.set_clipboard_data(text, html)

	def on_activate(self, event):
		if self.manager.enter_loads_only:
			self.on_load(event)
		else:
			self.on_paste(event)

	def on_count_mode_changed(self, event):
		selection = self.count_mode_combo.GetSelection()
		if selection == wx.NOT_FOUND:
			return
		self.manager.set_count_mode(self.count_mode_choices[selection][0])
		self.update_list()

	def on_toggle_pin_mark(self, event):
		self.manager.set_show_pin_mark(self.pin_mark_chk.GetValue())
		self.update_list()

	def on_toggle_enter_loads(self, event):
		self.manager.set_enter_loads_only(self.enter_loads_chk.GetValue())

	def on_paste(self, event):
		_mute_speech()
		if self._put_selected_on_clipboard() is None:
			_unmute_speech()
			return
		announcement = _paste_announcement_text(self.manager.items[0])
		core.callLater(PASTE_MUTE_FAILSAFE_MS, _failsafe_unmute, _muteState["generation"])
		targetWindow = getattr(self.plugin, "previousForegroundWindow", 0)
		expectedAccepts = getattr(self.plugin, "previousFocusAcceptsPaste", False)
		reopenRename = getattr(self.plugin, "previousFocusWasRename", False)
		dialogWindow = self.GetHandle()
		self.Close()
		core.callLater(
			PASTE_DELAY_MS, _paste_into_previous_window,
			targetWindow, PASTE_FOCUS_RETRY_LIMIT, expectedAccepts, reopenRename, announcement, dialogWindow
		)

	def on_load(self, event):
		_mute_speech()
		loaded = self._put_selected_on_clipboard()
		if loaded is None:
			_unmute_speech()
			return
		if not loaded:
			_unmute_speech()
			ui.message(_("Could not load the item to the clipboard"))
			return

		core.callLater(PASTE_MUTE_FAILSAFE_MS, _failsafe_unmute, _muteState["generation"])
		wx.CallAfter(self.Close)
		core.callLater(PASTE_UNMUTE_DELAY_MS, _finish_paste, _("Loaded to clipboard"))

	def on_delete(self, event):
		idx = self.get_selected_index()
		if idx is not None:
			self.manager.remove_item(idx)
			self.update_list()
			ui.message(_("Deleted"))

	def on_edit(self, event):
		idx = self.get_selected_index()
		if idx is None:
			return
		item = self.manager.items[idx]
		current_text = item["text"]
		is_pinned = item.get("pinned", False)
		# Retrieve the current display name (if any) and display it in the dialog
		current_display_name = item.get("display_name") if is_pinned else None
		dlg = EditTextDialog(self, _("Edit Item"), current_text, is_pinned, current_display_name)
		# prePopup/postPopup must bracket ShowModal, otherwise EVT_CHAR_HOOK
		# can silently fail to fire and the dialog looks open but does not
		# respond to keyboard input, with no visual cue for a blind user.
		gui.mainFrame.prePopup()
		try:
			result = dlg.ShowModal()
		finally:
			gui.mainFrame.postPopup()
		if result == wx.ID_OK and dlg.result_text is not None:
			self.manager.edit_item(idx, dlg.result_text, dlg.result_display_name)
			self.update_list()
			ui.message(_("Item edited"))
		dlg.Destroy()

	def on_pin(self, event):
		idx = self.get_selected_index()
		if idx is None:
			return
		current_idx = idx
		self.manager.toggle_pin(current_idx)
		self.update_list()
		wx.CallAfter(self._select_data_index, current_idx)
		is_pinned = self.manager.items[current_idx].get("pinned", False)
		ui.message(_("Pinned") if is_pinned else _("Unpinned"))

	def on_move_up(self, event):
		idx = self.get_selected_index()
		if idx is not None and idx > 0:
			self.manager.move_up(idx)
			self.update_list()
			new_idx = idx - 1
			if new_idx >= 0:
				self.list_ctrl.Select(new_idx)
				self.list_ctrl.Focus(new_idx)
				self.list_ctrl.EnsureVisible(new_idx)
			ui.message(_("Moved up"))

	def on_move_down(self, event):
		idx = self.get_selected_index()
		if idx is not None and idx < len(self.manager.items) - 1:
			self.manager.move_down(idx)
			self.update_list()
			new_idx = idx + 1
			if new_idx < len(self.manager.items):
				self.list_ctrl.Select(new_idx)
				self.list_ctrl.Focus(new_idx)
				self.list_ctrl.EnsureVisible(new_idx)
			ui.message(_("Moved down"))

	def on_clear_all(self, event):
		self.manager.clear_non_pinned()
		# "Clear All" previously only removed non-pinned items from the
		# dialog/JSON store and left the real Windows clipboard untouched,
		# so whatever was last pasted stayed on the clipboard. Empty the
		# system clipboard too so this action actually clears everything.
		clipboard_utils.clear_clipboard()
		self.plugin.last_clipboard_text = ""
		self.update_list()
		ui.message(_("Cleared all non-pinned items"))

	def on_context_menu(self, event):
		idx = self.get_selected_index()
		menu = wx.Menu()

		if idx is not None:
			# Order: Pin/Unpin, Move Up, Move Down, Edit, Delete, Clear All, Load to Clipboard
			is_pinned = self.manager.items[idx].get("pinned", False)
			pin_label = _("Unpin (Alt+P)") if is_pinned else _("Pin (Alt+P)")
			pin_item = menu.Append(wx.ID_ANY, pin_label)
			# Reordering inside a filtered view would swap with hidden neighbours
			if not self._is_filtering():
				move_up_item = menu.Append(wx.ID_ANY, _("Move Up (Shift+Up Arrow)"))
				move_down_item = menu.Append(wx.ID_ANY, _("Move Down (Shift+Down Arrow)"))
				self.Bind(wx.EVT_MENU, self.on_move_up, move_up_item)
				self.Bind(wx.EVT_MENU, self.on_move_down, move_down_item)
			edit_item = menu.Append(wx.ID_ANY, _("Edit (Alt+E)"))
			delete_item = menu.Append(wx.ID_ANY, _("Delete"))

			self.Bind(wx.EVT_MENU, self.on_pin, pin_item)
			self.Bind(wx.EVT_MENU, self.on_edit, edit_item)
			self.Bind(wx.EVT_MENU, self.on_delete, delete_item)

		clear_all_item = menu.Append(wx.ID_ANY, _("Clear All"))
		self.Bind(wx.EVT_MENU, self.on_clear_all, clear_all_item)

		if idx is not None:
			load_item = menu.Append(wx.ID_ANY, _("Load to Clipboard (Alt+L, no paste)"))
			self.Bind(wx.EVT_MENU, self.on_load, load_item)

		self.list_ctrl.PopupMenu(menu)
		menu.Destroy()

	def _handle_list_shortcut(self, key, modifiers, event):
		if modifiers == wx.MOD_ALT and key == ord("P"):
			self.on_pin(event)
			return True
		if modifiers == wx.MOD_ALT and key == ord("E"):
			self.on_edit(event)
			return True
		if modifiers == wx.MOD_SHIFT and key in (wx.WXK_UP, wx.WXK_DOWN) and not self._is_filtering():
			if key == wx.WXK_UP:
				self.on_move_up(event)
			else:
				self.on_move_down(event)
			return True
		return False

	def on_char(self, event):
		key = event.GetKeyCode()
		if event.GetModifiers() == wx.MOD_ALT and key == ord("N"):
			self.pin_mark_chk.SetValue(not self.pin_mark_chk.GetValue())
			self.on_toggle_pin_mark(event)
			ui.message(_("Show pin mark checked") if self.pin_mark_chk.GetValue() else _("Show pin mark not checked"))
			return
		if event.GetModifiers() == wx.MOD_ALT and key == ord("L"):
			self.on_load(event)
			return
		if wx.Window.FindFocus() is self.list_ctrl and self._handle_list_shortcut(key, event.GetModifiers(), event):
			return
		if key == wx.WXK_DELETE and wx.Window.FindFocus() is not self.search_ctrl:
			self.on_delete(event)
		elif key == wx.WXK_ESCAPE:
			if self.search_ctrl.GetValue():
				self.clear_search()
			else:
				self.Close()
		else:
			event.Skip()

	def on_close(self, event):
		self._closing = True
		self._stop_search_timers()
		self.Destroy()
