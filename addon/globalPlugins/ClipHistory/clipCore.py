# clipCore.py

import addonHandler
import globalPluginHandler
import wx
import gui
import ui
import api
import core
import scriptHandler
import json
import controlTypes
import keyboardHandler
import time
import logging
import ctypes
import ctypes.wintypes
import os
import nvwave
import speech
import textInfos
from controlTypes import State

addonHandler.initTranslation()
from . import clipboard_utils
from .clip import ClipHistoryManager, ClipHistoryDialog, format_item_display_text
log = logging.getLogger(__name__)

WM_CLIPBOARDUPDATE = 0x031D

WNDPROC = ctypes.WINFUNCTYPE(
	ctypes.c_int,
	ctypes.wintypes.HWND,
	ctypes.c_uint,
	ctypes.wintypes.WPARAM,
	ctypes.wintypes.LPARAM
)

class WNDCLASS(ctypes.Structure):
	_fields_ = [
		("style", ctypes.c_uint),
		("lpfnWndProc", ctypes.c_void_p),
		("cbClsExtra", ctypes.c_int),
		("cbWndExtra", ctypes.c_int),
		("hInstance", ctypes.wintypes.HINSTANCE),
		("hIcon", ctypes.c_void_p),
		("hCursor", ctypes.c_void_p),
		("hbrBackground", ctypes.c_void_p),
		("lpszMenuName", ctypes.wintypes.LPCWSTR),
		("lpszClassName", ctypes.wintypes.LPCWSTR),
	]

class GlobalPlugin(globalPluginHandler.GlobalPlugin):
	scriptCategory = "ClipHistory"

	def __init__(self):
		super().__init__()
		try:
			self.manager = ClipHistoryManager()
			self.last_clipboard_text = ""
			self.dialog = None
			self._clipboard_listener_disabled = False
			self._disable_timer = None
			self._last_clipboard_process_time = 0
			self._clipboard_throttle_ms = 50
			self._incremental_load_index = 0

			self._setup_api_types()

			self._hwnd = None
			self._wndclass = None
			self._wndproc_callback = None
			self._setup_clipboard_listener()

			self._tap_count = 0
			self._last_tap_time = 0
			self._tap_timer = None
			self._tap_threshold = 0.5

			log.info("ClipHistory plugin initialized")
		except Exception as e:
			log.error(f"ClipHistory initialization failed: {e}", exc_info=True)

	def _setup_api_types(self):
		user32 = ctypes.windll.user32

		user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASS)]
		user32.RegisterClassW.restype = ctypes.c_uint16

		user32.CreateWindowExW.argtypes = [
			ctypes.c_uint, ctypes.wintypes.LPCWSTR, ctypes.wintypes.LPCWSTR,
			ctypes.c_uint, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
			ctypes.wintypes.HWND, ctypes.wintypes.HMENU, ctypes.wintypes.HINSTANCE,
			ctypes.c_void_p
		]
		user32.CreateWindowExW.restype = ctypes.wintypes.HWND

		user32.AddClipboardFormatListener.argtypes = [ctypes.wintypes.HWND]
		user32.AddClipboardFormatListener.restype = ctypes.wintypes.BOOL

		user32.DefWindowProcW.argtypes = [
			ctypes.wintypes.HWND, ctypes.c_uint,
			ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM
		]
		user32.DefWindowProcW.restype = ctypes.c_int

		user32.RemoveClipboardFormatListener.argtypes = [ctypes.wintypes.HWND]
		user32.RemoveClipboardFormatListener.restype = ctypes.wintypes.BOOL

		user32.DestroyWindow.argtypes = [ctypes.wintypes.HWND]
		user32.DestroyWindow.restype = ctypes.wintypes.BOOL

		user32.UnregisterClassW.argtypes = [ctypes.wintypes.LPCWSTR, ctypes.wintypes.HINSTANCE]
		user32.UnregisterClassW.restype = ctypes.wintypes.BOOL

	def _setup_clipboard_listener(self):
		hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
		self._className = "ClipHistoryListenerClass"

		self._wndproc_callback = WNDPROC(self._wnd_proc)

		wndclass = WNDCLASS()
		wndclass.lpszClassName = self._className
		wndclass.hInstance = hinst
		wndclass.lpfnWndProc = ctypes.cast(self._wndproc_callback, ctypes.c_void_p)

		register_result = ctypes.windll.user32.RegisterClassW(ctypes.byref(wndclass))
		if not register_result:
			error_code = ctypes.windll.kernel32.GetLastError()
			if error_code != 1410:
				raise ctypes.WinError(error_code)

		self._hwnd = ctypes.windll.user32.CreateWindowExW(
			0, self._className, "ClipHistory Listener",
			0, 0, 0, 0, 0, 0, 0, hinst, None
		)
		if not self._hwnd:
			raise ctypes.WinError()

		if not ctypes.windll.user32.AddClipboardFormatListener(self._hwnd):
			raise ctypes.WinError()

		self._wndclass = wndclass
		log.info("Clipboard listener registered")

	def _wnd_proc(self, hwnd, msg, wparam, lparam):
		if msg == WM_CLIPBOARDUPDATE:
			self._on_clipboard_update()
		return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wparam, lparam)

	def _on_clipboard_update(self):
		if self._clipboard_listener_disabled:
			return

		current_time = time.time() * 1000
		if current_time - self._last_clipboard_process_time < self._clipboard_throttle_ms:
			return
		self._last_clipboard_process_time = current_time

		try:
			data = clipboard_utils.get_clipboard_data()
			if not data:
				return
			text = data.get('text')
			if not text and data.get('html'):
				# Some sources (e.g. a website's "Copy" button on a code
				# block, confirmed with a PowerShell/cmd snippet) only
				# populate the HTML clipboard format and never set
				# CF_UNICODETEXT, so the item was silently skipped by the
				# text-only check below. Derive a plain-text fallback from
				# the HTML fragment so it still gets captured.
				text = clipboard_utils.html_to_text(data['html'])
				data['text'] = text
			if text and text != self.last_clipboard_text:
				was_added = self.manager.add_item(data)
				self.last_clipboard_text = text
				# log.info(f"New clipboard item captured: {text[:50]}")
				if was_added:
					self.play_sound("Added.wav")
				else:
					self.play_sound("duplicate.wav")
				if self.dialog and self.dialog.IsShown():
					wx.CallAfter(self.dialog.update_list)
		except Exception as e:
			log.warning(f"Clipboard update error: {e}")

	def play_sound(self, filename):
		try:
			path = os.path.join(os.path.dirname(__file__), filename.lower())
			nvwave.playWaveFile(path)
		except Exception:
			log.warning("Could not play sound %s", filename, exc_info=True)

	def isEditable(self):
# attempt to determine if pasting will work for the current focus
		focus = api.getFocusObject()
		try:
			focus.makeTextInfo(textInfos.POSITION_CARET)
			hasCaret = True
			# log.info("POSITION_CARET text info creation succeeded")
		except Exception as e:
			hasCaret = False
			# log.info("POSITION_CARET text info creation failed: %s", e)
		
		states = getattr(focus, "states", set())

		""" diagnostics to help refine editable focus tests:
		role_value = focus.role
		try:
			role_name = controlTypes.Role(role_value).name
		except (TypeError, ValueError, AttributeError):
			role_name = repr(role_value)
		
		state_names = []
		for state in states:
			try:
				state_names.append(State(state).name)
			except (TypeError, ValueError, AttributeError):
				state_names.append(repr(state))
		log.info(f"window={focus.windowText}")
		log.info("focus role: %s (raw %r)", role_name, role_value)
		log.info("focus states: %s (raw %r)", state_names, states)
		log.info("DOCUMENT=%s; EDITABLETEXT=%s", controlTypes.Role.DOCUMENT.name, controlTypes.Role.EDITABLETEXT.name)
		log.info("current role matches DOCUMENT/EDITABLETEXT: %s", role_value in (controlTypes.Role.DOCUMENT, controlTypes.Role.EDITABLETEXT))
		log.info("hasCaret=%s; state includes EDITABLE=%s", hasCaret, State.EDITABLE in states)
		"""

		if State.READONLY in states:
			# log.info("Focus is read-only; not editable")
			return False

		return (
			focus.role in (controlTypes.Role.EDITABLETEXT, controlTypes.Role.DOCUMENT)
			or (
				hasCaret
				and State.EDITABLE in states
				)
		)

	def _release_modifier_keys(self):
		"""Release held modifier keys in case the target window mixes the trigger gesture with ctrl+v. This was necessary in Notepad++ when the incremental clipboard gesture was customized to include modifiers other than Win."""
		user32 = ctypes.windll.user32
		KEYEVENTF_KEYUP = 0x0002
		for key in (0xA0, 0xA1, 0xA2, 0xA3, 0xA4, 0xA5):
			user32.keybd_event(key, 0, KEYEVENTF_KEYUP, 0)
		log.debug("Released Shift, Ctrl, and Alt modifier keys before paste")

	def paste_current_clipboard(self, feedback_text=None):
		"""Paste the clipboard, plus incremental clipboard announcement if appropriate """
		if self.isEditable():
			speech.cancelSpeech()
			self._release_modifier_keys()
			try:
				keyboardHandler.KeyboardInputGesture.fromName("control+v").send()
				log.debug("Ctrl+V sent via KeyboardInputGesture")
			except Exception as e:
				log.warning("KeyboardInputGesture failed: %s; using fallback", e)
				user32 = ctypes.windll.user32
				VK_CONTROL = 0x11
				VK_V = 0x56
				KEYEVENTF_KEYUP = 0x0002
				user32.keybd_event(VK_CONTROL, 0, 0, 0)
				user32.keybd_event(VK_V, 0, 0, 0)
				user32.keybd_event(VK_V, 0, KEYEVENTF_KEYUP, 0)
				user32.keybd_event(VK_CONTROL, 0, KEYEVENTF_KEYUP, 0)
			
			self.play_sound("pasted.wav")
			if feedback_text:
				ui.message(feedback_text)
		else:
			self.play_sound("error.wav")
	
	def _read_history_item(self, index):
		"""Read one item from the on-disk history in newest-first order."""
		try:
			with open(self.manager.data_path, "r", encoding="utf-8") as history_file:
				items = json.load(history_file)
			if not isinstance(items, list):
				log.warning("Clipboard history has an unexpected format: %s", type(items).__name__)
				return None
			valid_items = []
			for entry in items:
				if isinstance(entry, str) and entry:
					valid_items.append({"text": entry, "html": None})
				elif isinstance(entry, dict) and isinstance(entry.get("text"), str) and entry["text"]:
					valid_items.append(entry)
			if not valid_items:
				log.warning("Clipboard history contains no loadable text items: %s", self.manager.data_path)
				return None
			return valid_items[index % len(valid_items)], len(valid_items)
		except (OSError, ValueError) as e:
			log.warning("Could not read clipboard history for incremental clipboard at %s: %s", self.manager.data_path, e, exc_info=True)
			return None

	def _load_incremental_item(self):
		try:
			result = self._read_history_item(self._incremental_load_index)
			if result is None:
				log.warning("Incremental clipboard load stopped: no readable history item at index %d", self._incremental_load_index)
				self.play_sound("Error.wav")
				return
			item, item_count = result
			current_index = self._incremental_load_index % item_count
			wrapped = current_index == item_count - 1
			text = item["text"]
			display_text = format_item_display_text(item)
			if not clipboard_utils.set_clipboard_data(text, item.get("html")):
				log.error("Incremental clipboard load failed while setting clipboard data")
				self.play_sound("Error.wav")
				return
			self.suppress_clipboard_next()
			self.last_clipboard_text = text
			self._incremental_load_index = (current_index + 1) % item_count
			# log.info("Loaded clipboard history item %d of %d incrementally", current_index + 1, item_count)
			if self.manager.incremental_action == "paste":
				feedback_text = display_text
				if wrapped:
					feedback_text = _("Wrapped to top") + " " + feedback_text
				self.paste_current_clipboard(feedback_text=feedback_text)
			else:
				message = _("Ready") + " " + display_text
				if wrapped:
					message = _("Wrapped to top") + " " + message
				ui.message(message)
		except Exception:
			log.exception("Unexpected error during incremental clipboard")
			self.play_sound("Error.wav")

	def _reset_incremental_clipboard(self):
		self._incremental_load_index = 0
		ui.message(_("Incremental clipboard reset"))

	def suppress_clipboard_next(self):
		if self._disable_timer and self._disable_timer.IsRunning():
			self._disable_timer.Stop()
		self._clipboard_listener_disabled = True
		self._disable_timer = core.callLater(500, self._enable_clipboard_listener)

	def _enable_clipboard_listener(self):
		self._clipboard_listener_disabled = False
		self._disable_timer = None

	def terminate(self):
		# Cancel the debounced clipboard re-enable timer so it cannot fire
		# against a plugin instance that no longer owns valid state.
		if self._disable_timer and self._disable_timer.IsRunning():
			self._disable_timer.Stop()
		self._disable_timer = None

		# Cancel the multi-tap gesture timer. Without this, a windows+v tap
		# pending at the moment of a reload would fire _execute_tap_action
		# against a dead instance.
		if self._tap_timer and self._tap_timer.IsRunning():
			self._tap_timer.Stop()
		self._tap_timer = None

		if self._hwnd:
			ctypes.windll.user32.RemoveClipboardFormatListener(self._hwnd)
			ctypes.windll.user32.DestroyWindow(self._hwnd)
			self._hwnd = None
		if self._wndclass:
			hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
			ctypes.windll.user32.UnregisterClassW(self._className, hinst)
			self._wndclass = None
		self._wndproc_callback = None
		if self.dialog:
			self.dialog.Destroy()
		if hasattr(self, 'manager'):
			# Force an immediate, synchronous save on shutdown instead of the
			# debounced save. A debounced wx.CallLater scheduled here may
			# never fire once NVDA finishes unloading the add-on, silently
			# losing the most recent clipboard entry.
			self.manager.save(immediate=True)
		log.info("ClipHistory plugin terminated")

	def _execute_tap_action(self):
		log.debug(f"_execute_tap_action called with count: {self._tap_count}")
		try:
			if self._tap_count == 1:
				self.show_dialog()
			elif self._tap_count == 2:
				self._load_incremental_item()
			elif self._tap_count >= 3:
				self._reset_incremental_clipboard()
		except Exception as e:
			log.error(f"Error in tap action: {e}")
		finally:
			self._tap_count = 0
			self._tap_timer = None

	def event_gainFocus(self, obj, nextHandler):
		# When the ClipHistory context menu opens, NVDA announces "Context menu"
		# and nothing is selected. Suppress that and move to the first item so
		# its name is spoken instead.
		try:
			dlg = self.dialog
			if (
				dlg
				and dlg.IsShown()
				and obj.role == controlTypes.Role.POPUPMENU
				and obj.windowClassName == "#32768"
				and not getattr(self, "_menuPrimed", False)
			):
				self._menuPrimed = True
				def _selectFirst():
					try:
						keyboardHandler.KeyboardInputGesture.fromName("downArrow").send()
					finally:
						core.callLater(300, self._resetMenuPrimed)
				core.callLater(0, _selectFirst)
				return
		except Exception:
			log.exception("context menu focus hook failed")
		nextHandler()

	def _resetMenuPrimed(self):
		self._menuPrimed = False

	@scriptHandler.script(gesture="kb:windows+v", description=_("Single press opens history dialog; double-tap performs incremental clipboard action; triple-tap resets incremental clipboard to top"))
	def script_openClipHistory(self, gesture):
		current_time = time.time()
		if current_time - self._last_tap_time > self._tap_threshold:
			self._tap_count = 0
			if self._tap_timer and self._tap_timer.IsRunning():
				self._tap_timer.Stop()

		self._tap_count += 1
		self._last_tap_time = current_time

		if self._tap_timer and self._tap_timer.IsRunning():
			self._tap_timer.Stop()

		self._tap_timer = core.callLater(int(self._tap_threshold * 1000), self._execute_tap_action)

	def show_dialog(self):
		if self.dialog and self.dialog.IsShown():
			self.dialog.Raise()
			return
		self.dialog = ClipHistoryDialog(gui.mainFrame, self.manager, self)
		gui.mainFrame.prePopup()
		self.dialog.Show()
		self.dialog.CentreOnScreen()
		self.dialog.Raise()
		gui.mainFrame.postPopup()
		log.info("Dialog shown")
