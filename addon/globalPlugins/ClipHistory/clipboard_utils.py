# clipboard_utils.py

import ctypes
from ctypes import wintypes
import logging
import hashlib
import re
import time
import html as html_lib
import addonHandler

addonHandler.initTranslation()
log = logging.getLogger(__name__)

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

CF_UNICODETEXT = 13
_HTML_FORMAT_ID = None
MAX_CLIPBOARD_SIZE = 5 * 1024 * 1024
OPEN_CLIPBOARD_ATTEMPTS = 6
OPEN_CLIPBOARD_DELAY_SECONDS = 0.01
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HTML_NOISE_RE = re.compile(r"<!--.*?-->|<(style|script)\b[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)

kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalLock.restype = ctypes.c_void_p
kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalUnlock.restype = wintypes.BOOL
kernel32.GlobalSize.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalSize.restype = ctypes.c_size_t
kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
kernel32.GlobalFree.restype = wintypes.HGLOBAL

user32.OpenClipboard.argtypes = [wintypes.HWND]
user32.OpenClipboard.restype = wintypes.BOOL
user32.CloseClipboard.argtypes = []
user32.CloseClipboard.restype = wintypes.BOOL
user32.EmptyClipboard.argtypes = []
user32.EmptyClipboard.restype = wintypes.BOOL
user32.GetClipboardData.argtypes = [wintypes.UINT]
user32.GetClipboardData.restype = wintypes.HANDLE
user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
user32.SetClipboardData.restype = wintypes.HANDLE
user32.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
user32.RegisterClipboardFormatW.restype = wintypes.UINT

class ClipboardBusyError(Exception):
	pass

def _open_clipboard_with_retry():
	for attempt in range(OPEN_CLIPBOARD_ATTEMPTS):
		if user32.OpenClipboard(0):
			return True
		time.sleep(OPEN_CLIPBOARD_DELAY_SECONDS)
	return False

def _get_html_format_id():
	global _HTML_FORMAT_ID
	if _HTML_FORMAT_ID is None:
		_HTML_FORMAT_ID = user32.RegisterClipboardFormatW("HTML Format")
	return _HTML_FORMAT_ID

def _read_unicode_text(handle):
	if not handle:
		return None
	size = kernel32.GlobalSize(handle)
	if size == 0:
		log.warning("GlobalSize returned 0 for CF_UNICODETEXT")
		return None

	if size > MAX_CLIPBOARD_SIZE:
		log.warning(f"Clipboard text too large ({size} bytes), truncating to {MAX_CLIPBOARD_SIZE} bytes")
		size = MAX_CLIPBOARD_SIZE

	ptr = kernel32.GlobalLock(handle)
	if not ptr:
		log.warning("GlobalLock returned NULL for CF_UNICODETEXT")
		return None
	try:
		num_chars = size // 2
		text = ctypes.wstring_at(ptr, num_chars)
		terminatorIndex = text.find("\x00")
		if terminatorIndex != -1:
			text = text[:terminatorIndex]
		return text
	except Exception as e:
		log.warning(f"Error reading CF_UNICODETEXT: {e}")
		return None
	finally:
		kernel32.GlobalUnlock(handle)

def _read_html(handle):
	if not handle:
		return None
	size = kernel32.GlobalSize(handle)
	if size == 0:
		log.warning("GlobalSize returned 0 for CF_HTML")
		return None

	if size > MAX_CLIPBOARD_SIZE:
		log.warning(f"Clipboard HTML too large ({size} bytes), skipping")
		return None

	ptr = kernel32.GlobalLock(handle)
	if not ptr:
		log.warning("GlobalLock returned NULL for CF_HTML")
		return None
	try:
		data = ctypes.string_at(ptr, size)
	except Exception as e:
		log.warning(f"Error reading CF_HTML bytes: {e}")
		return None
	finally:
		kernel32.GlobalUnlock(handle)

	try:
		start_offset = _read_header_offset(data, b"StartFragment:")
		end_offset = _read_header_offset(data, b"EndFragment:")
	except ValueError as e:
		log.warning(f"Failed to parse fragment offsets: {e}")
		return None

	if not (0 <= start_offset < end_offset <= len(data)):
		log.warning(f"Invalid fragment offsets: start={start_offset}, end={end_offset}, length={len(data)}")
		return None

	return data[start_offset:end_offset].decode('utf-8', errors='replace')

def _read_header_offset(data, marker):
	marker_idx = data.find(marker)
	if marker_idx == -1:
		raise ValueError(f"missing {marker.decode('ascii')} header")
	line = data[marker_idx + len(marker):].split(b"\n")[0]
	return int(line.strip())

def html_to_text(fragment_html):
	# Best-effort plain-text fallback for clipboard sources that only ever
	# populate the HTML format (no CF_UNICODETEXT), such as some websites'
	# "Copy" buttons on a code block. Strips tags and unescapes entities;
	# not a full HTML parse, just enough to keep the item capturable and
	# readable in the history list.
	if not fragment_html:
		return None
	try:
		stripped = _HTML_TAG_RE.sub("", _HTML_NOISE_RE.sub("", fragment_html))
		text = html_lib.unescape(stripped).strip()
		return text or None
	except Exception as e:
		log.warning(f"Error converting HTML fragment to text: {e}")
		return None

def get_clipboard_data():
	if not _open_clipboard_with_retry():
		log.debug("Clipboard is busy, caller should retry")
		raise ClipboardBusyError()

	result = {'text': None, 'html': None}
	try:
		handle = user32.GetClipboardData(CF_UNICODETEXT)
		if handle:
			result['text'] = _read_unicode_text(handle)

		html_format = _get_html_format_id()
		handle = user32.GetClipboardData(html_format)
		if handle:
			result['html'] = _read_html(handle)
	except Exception as e:
		log.warning(f"Error reading clipboard: {e}")
	finally:
		user32.CloseClipboard()

	if result['text'] is None and result['html'] is None:
		return None

	hash_input = (result.get('text') or '') + (result.get('html') or '')
	result['hash'] = hashlib.sha256(hash_input.encode('utf-8')).hexdigest()
	return result

def _set_unicode_text(text):
	if not text:
		return False
	size = (len(text) + 1) * 2
	h_mem = kernel32.GlobalAlloc(0x0042, size)
	if not h_mem:
		return False
	ptr = kernel32.GlobalLock(h_mem)
	if not ptr:
		kernel32.GlobalFree(h_mem)
		return False
	try:
		ctypes.memmove(ptr, text.encode('utf-16-le'), size - 2)
	finally:
		kernel32.GlobalUnlock(h_mem)
	user32.SetClipboardData(CF_UNICODETEXT, h_mem)
	return True

def _set_html(html):
	if not html:
		return False
	fragment_bytes = html.encode('utf-8')
	prefix_bytes = b"<html><body>\r\n<!--StartFragment-->"
	suffix_bytes = b"<!--EndFragment-->\r\n</body></html>"
	header_template = (
		"Version:0.9\r\n"
		"StartHTML:{:010d}\r\n"
		"EndHTML:{:010d}\r\n"
		"StartFragment:{:010d}\r\n"
		"EndFragment:{:010d}\r\n"
	)
	header_length = len(header_template.format(0, 0, 0, 0).encode('ascii'))
	start_html = header_length
	start_fragment = start_html + len(prefix_bytes)
	end_fragment = start_fragment + len(fragment_bytes)
	end_html = end_fragment + len(suffix_bytes)
	header = header_template.format(start_html, end_html, start_fragment, end_fragment)
	final_data = header.encode('ascii') + prefix_bytes + fragment_bytes + suffix_bytes + b"\x00"
	size = len(final_data)

	h_mem = kernel32.GlobalAlloc(0x0042, size)
	if not h_mem:
		return False
	ptr = kernel32.GlobalLock(h_mem)
	if not ptr:
		kernel32.GlobalFree(h_mem)
		return False
	try:
		ctypes.memmove(ptr, final_data, size)
	finally:
		kernel32.GlobalUnlock(h_mem)

	if not user32.SetClipboardData(_get_html_format_id(), h_mem):
		kernel32.GlobalFree(h_mem)
		return False
	return True

def set_clipboard_data(text, html=None):
	if not user32.OpenClipboard(0):
		return False
	try:
		user32.EmptyClipboard()
		success = _set_unicode_text(text)
		if html:
			_set_html(html)
	except Exception as e:
		log.warning(f"Error setting clipboard: {e}")
		success = False
	finally:
		user32.CloseClipboard()
	return success

def clear_clipboard():
	# Used by "Clear"/"Clear All" so clearing the history also empties the
	# real Windows clipboard, instead of leaving whatever was last pasted
	# sitting there after the in-dialog/JSON history has been wiped.
	if not user32.OpenClipboard(0):
		log.warning("Failed to open clipboard for clearing")
		return False
	try:
		user32.EmptyClipboard()
	except Exception as e:
		log.warning(f"Error clearing clipboard: {e}")
		return False
	finally:
		user32.CloseClipboard()
	return True
