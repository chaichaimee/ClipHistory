# clip.py

import wx
import os
import json
import ui
import api
import core
import gui
import addonHandler
import globalVars
import logging
import time
import ctypes
import threading
import shutil
import speech
import nvwave

addonHandler.initTranslation()
from . import clipboard_utils
log = logging.getLogger(__name__)

MAX_HISTORY_ITEMS = 500
SAVE_DEBOUNCE_MS = 500
COMPARE_CHUNK_BYTES = 64 * 1024
SEARCH_FILTER_DELAY_MS = 120
SEARCH_COUNT_DELAY_MS = 600


def format_item_display_text(item):
	text = item.get("text", "")
	if item.get("pinned") and item.get("display_name"):
		display_text = f"{item['display_name']} {len(text)} characters"
	else:
		display_text = text[:200] + "..." if len(text) > 200 else text
	return display_text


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
		self.settings_path = os.path.join(self._get_addon_dir(), "settings.json")
		self.incremental_action = "load"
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

	def _load_settings(self):
		try:
			with open(self.settings_path, "r", encoding="utf-8") as settings_file:
				settings = json.load(settings_file)
			if isinstance(settings, dict) and settings.get("incrementalAction") in ("load", "paste"):
				self.incremental_action = settings["incrementalAction"]
		except FileNotFoundError:
			pass
		except (OSError, ValueError) as e:
			log.warning("Failed to load settings: %s", e)

	def set_incremental_action(self, value):
		if value not in ("load", "paste"):
			return
		self.incremental_action = value
		temp_path = f"{self.settings_path}.tmp"
		try:
			with open(temp_path, "w", encoding="utf-8") as settings_file:
				json.dump({"incrementalAction": value}, settings_file, indent=2)
				settings_file.flush()
				os.fsync(settings_file.fileno())
			os.replace(temp_path, self.settings_path)
		except OSError as e:
			log.error("Failed to save settings: %s", e)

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
			return False
		text = data['text']
		html = data.get('html')

		with self._items_lock:
			is_new = True
			for i, item in enumerate(self.items):
				if item["text"] == text:
					is_new = False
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
		return is_new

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
		self._filter_timer = None
		self._count_timer = None
		self._last_announced_count = None
		self._hide_unpinned_items = False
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

		btn_sizer = wx.BoxSizer(wx.HORIZONTAL)
		self.paste_btn = wx.Button(panel, label=_("Paste"))
		self.paste_btn.Bind(wx.EVT_BUTTON, self.on_paste)
		
		self.incremental_action_radio = wx.RadioBox(
			panel,
			label=_("Incremental clipboard action:"),
			choices=[_("Place on clipboard"), _("Paste")],
			style=wx.RA_SPECIFY_ROWS
		)
		self.incremental_action_radio.SetSelection(0 if self.manager.incremental_action == "load" else 1)
		self.incremental_action_radio.Bind(wx.EVT_RADIOBOX, self.on_change_incremental_action)
		sizer.Add(self.incremental_action_radio, 0, wx.EXPAND | wx.ALL, 5)

		self.close_btn = wx.Button(panel, wx.ID_CANCEL, label=_("Close"))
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

	def _is_searching(self):
		return bool(self.search_ctrl.GetValue().strip())

	def _is_filtering(self):
		return self._hide_unpinned_items or self._is_searching()

	def update_list(self, keep_selection=True, announce_count=True):
		selected_data_idx = self.get_selected_index() if keep_selection else None
		query = self.search_ctrl.GetValue()
		folded_query = query.casefold() if query.strip() else ""
		self.list_ctrl.DeleteAllItems()
		for idx, item in enumerate(list(self.manager.items)):
			if self._hide_unpinned_items and not item.get("pinned", False):
				continue
			if folded_query and not self._item_matches(item, folded_query):
				continue
			marker = "📌" if item.get("pinned") else " "
			list_idx = self.list_ctrl.InsertItem(
				self.list_ctrl.GetItemCount(), marker + format_item_display_text(item)
			)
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
		count = self.list_ctrl.GetItemCount()
		if announce_count:
			self._schedule_count_announcement(count)
		return count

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

	def _count_message(self, count):
		if count == 0:
			return _("No matches")
		if count == 1:
			return _("1 match")
		return _("{count} matches").format(count=count)

	def _schedule_count_announcement(self, count):
		if self._closing or not self._is_searching():
			self._last_announced_count = None
			if self._count_timer is not None:
				self._count_timer.Stop()
				self._count_timer = None
			return
		if count == self._last_announced_count:
			if self._count_timer is not None:
				self._count_timer.Stop()
				self._count_timer = None
			return
		if self._count_timer is not None:
			self._count_timer.Stop()
		self._count_timer = wx.CallLater(SEARCH_COUNT_DELAY_MS, self._announce_count)

	def _announce_count(self):
		self._count_timer = None
		if self._closing or not self._is_searching():
			return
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
		if not self._is_searching():
			self._last_announced_count = None

	def on_search_enter(self, event):
		self._stop_search_timers()
		self.update_list(keep_selection=False, announce_count=False)
		if self.list_ctrl.GetItemCount() == 0:
			self._last_announced_count = 0
			ui.message(_("No matches"))
			return
		self.list_ctrl.SetFocus()

	def clear_search(self):
		self._stop_search_timers()
		self._last_announced_count = None
		self.search_ctrl.ChangeValue("")
		self.update_list()
		self.list_ctrl.SetFocus()
		message = _("Pinned items only") if self._hide_unpinned_items else _("Full list")
		core.callLater(150, ui.message, message)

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
		self.on_paste(event)

	def on_change_incremental_action(self, event):
		value = "load" if self.incremental_action_radio.GetSelection() == 0 else "paste"
		self.manager.set_incremental_action(value)

	def on_paste(self, event):
		loaded = self._put_selected_on_clipboard()
		if loaded is None:
			return
		if not loaded:
			self.plugin.play_sound("error.wav")
			return
		plugin = self.plugin
		self.Close()
		core.callLater(50, plugin.paste_current_clipboard)

	def on_load(self, event):
		loaded = self._put_selected_on_clipboard()
		if loaded is None:
			return
		if not loaded:
			self.plugin.play_sound("error.wav")
			return

		wx.CallAfter(self.Close)
		self.plugin.play_sound("loaded.wav")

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
		wx.CallAfter(self._restore_selection, current_idx)
		is_pinned = self.manager.items[current_idx].get("pinned", False)
		ui.message(_("Pinned") if is_pinned else _("Unpinned"))

	def on_move_up(self, event):
		idx = self.get_selected_index()
		if idx is not None and idx > 0:
			self.manager.move_up(idx)
			self.update_list()
			new_idx = idx - 1
			self.list_ctrl.Select(new_idx)
			self.list_ctrl.Focus(new_idx)
			self.list_ctrl.EnsureVisible(new_idx)
			above_item = self.list_ctrl.GetItemText(idx)
			ui.message(_("Moved above {item}").format(item=above_item))

	def on_move_down(self, event):
		idx = self.get_selected_index()
		if idx is not None and idx < len(self.manager.items) - 1:
			self.manager.move_down(idx)
			self.update_list()
			new_idx = idx + 1
			self.list_ctrl.Select(new_idx)
			self.list_ctrl.Focus(new_idx)
			self.list_ctrl.EnsureVisible(new_idx)
			below_item = self.list_ctrl.GetItemText(idx)
			ui.message(_("Moved below {item}").format(item=below_item))

	def on_move_to_top(self, event):
		idx = self.get_selected_index()
		if idx is not None and idx > 0:
			self.manager.move_to_top(idx)
			self.update_list()
			self.list_ctrl.Select(0)
			self.list_ctrl.Focus(0)
			self.list_ctrl.EnsureVisible(0)

	def on_clear_unpinned_items(self, event):
		unpinned_count = sum(1 for item in self.manager.items if not item.get("pinned", False))
		self.manager.clear_non_pinned()
		self.update_list()
		if unpinned_count:
			ui.message(_("Cleared {count} unpinned items").format(count=unpinned_count))
		else:
			ui.message(_("No unpinned items to clear"))

	def on_toggle_hide_unpinned_items(self, event):
		self._hide_unpinned_items = event.IsChecked()
		self.update_list()

	def on_context_menu(self, event):
		idx = self.get_selected_index()
		menu = wx.Menu()

		if idx is not None:
			""" Actions include their dialog hotkeys for discoverability. """
			is_pinned = self.manager.items[idx].get("pinned", False)
			pin_label = _("Unp&in (Alt+i)") if is_pinned else _("P&in (Alt+i)")
			pin_item = menu.Append(wx.ID_ANY, pin_label)
			if not self._is_filtering():
				move_up_item = menu.Append(wx.ID_ANY, _("Move &up (Shift+Alt+Up)"))
				move_down_item = menu.Append(wx.ID_ANY, _("Move down (Shift+Alt+Down)"))
				move_to_top_item = menu.Append(wx.ID_ANY, _("Move to &top"))
				self.Bind(wx.EVT_MENU, self.on_move_up, move_up_item)
				self.Bind(wx.EVT_MENU, self.on_move_down, move_down_item)
				self.Bind(wx.EVT_MENU, self.on_move_to_top, move_to_top_item)
				
			hide_unpinned_item = menu.AppendCheckItem(wx.ID_ANY, _("Hide Unpinned Items"))
			hide_unpinned_item.Check(self._hide_unpinned_items)
			clear_unpinned_item = menu.Append(wx.ID_ANY, _("Clear Unpinned Items"))
			self.Bind(wx.EVT_MENU, self.on_pin, pin_item)
			self.Bind(wx.EVT_MENU, self.on_toggle_hide_unpinned_items, hide_unpinned_item)
			self.Bind(wx.EVT_MENU, self.on_clear_unpinned_items, clear_unpinned_item)
			menu.AppendSeparator()
			
			edit_item = menu.Append(wx.ID_ANY, _("Edit (Alt+e)"))
			delete_item = menu.Append(wx.ID_ANY, _("Delete (Del)"))
			self.Bind(wx.EVT_MENU, self.on_edit, edit_item)
			self.Bind(wx.EVT_MENU, self.on_delete, delete_item)
			
			paste_item = menu.Append(wx.ID_ANY, _("Paste (Enter)"))
			load_item = menu.Append(wx.ID_ANY, _("P&lace on Clipboard (Alt+l)"))
			self.Bind(wx.EVT_MENU, self.on_paste, paste_item)
			self.Bind(wx.EVT_MENU, self.on_load, load_item)

		self.list_ctrl.PopupMenu(menu)
		menu.Destroy()

	def on_char(self, event):
		key = event.GetKeyCode()
		if ord("A") <= key <= ord("Z"):
			key = ord(chr(key).lower())
		mods = event.GetModifiers()
		list_has_focus = wx.Window.FindFocus() is self.list_ctrl
		actions = {
			(0, wx.WXK_ESCAPE): lambda: self.clear_search() if self.search_ctrl.GetValue() else self.Close(),
		}
		if list_has_focus:
			actions.update({
				(0, wx.WXK_DELETE): lambda: self.on_delete(event),
				(wx.MOD_ALT, ord("l")): lambda: self.on_load(event),
				(wx.MOD_ALT, ord("i")): lambda: self.on_pin(event),
				(wx.MOD_ALT, ord("e")): lambda: self.on_edit(event),
				(wx.MOD_ALT | wx.MOD_SHIFT, wx.WXK_UP): lambda: self.on_move_up(event),
				(wx.MOD_ALT | wx.MOD_SHIFT, wx.WXK_DOWN): lambda: self.on_move_down(event),
			})
		action = actions.get((mods, key))
		if action:
			action()
		else:
			event.Skip()

	def on_close(self, event):
		self._closing = True
		self._stop_search_timers()
		if self.plugin.dialog is self:
			self.plugin.dialog = None
		self.Destroy()
