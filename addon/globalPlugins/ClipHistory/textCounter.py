# textCounter.py

import ctypes
from logHandler import log

COUNT_MODE_CHARACTER = "character"
COUNT_MODE_WORD = "word"
COUNT_MODE_NONE = "none"
COUNT_MODES = (COUNT_MODE_CHARACTER, COUNT_MODE_WORD, COUNT_MODE_NONE)
DEFAULT_COUNT_MODE = COUNT_MODE_CHARACTER

UBRK_WORD = 1
UBRK_DONE = -1
# Rule status values below this limit mark spaces and punctuation segments
UBRK_WORD_NONE_LIMIT = 100
ICU_LIBRARY_NAMES = ("icu.dll", "icuuc.dll")
ICU_MIN_VERSION = 50
ICU_MAX_VERSION = 99
THAI_SELF_TEST_TEXT = "\u0e09\u0e31\u0e19\u0e23\u0e31\u0e01\u0e40\u0e18\u0e2d"

_icuCounter = None
_icuLoadAttempted = False


class _IcuWordCounter:
	def __init__(self, library, suffix):
		self._open = self._bind(
			library, "ubrk_open", suffix, ctypes.c_void_p,
			[ctypes.c_int, ctypes.c_char_p, ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p]
		)
		self._next = self._bind(library, "ubrk_next", suffix, ctypes.c_int32, [ctypes.c_void_p])
		self._status = self._bind(library, "ubrk_getRuleStatus", suffix, ctypes.c_int32, [ctypes.c_void_p])
		self._close = self._bind(library, "ubrk_close", suffix, None, [ctypes.c_void_p])

	@staticmethod
	def _bind(library, name, suffix, restype, argtypes):
		function = getattr(library, name + suffix)
		function.restype = restype
		function.argtypes = argtypes
		return function

	def count(self, text):
		utf16Bytes = text.encode("utf-16-le", errors="surrogatepass")
		unitCount = len(utf16Bytes) // 2
		textBuffer = ctypes.create_string_buffer(utf16Bytes, len(utf16Bytes) + 2)
		errorCode = ctypes.c_int32(0)
		iterator = self._open(UBRK_WORD, b"", textBuffer, unitCount, ctypes.byref(errorCode))
		if errorCode.value > 0 or not iterator:
			raise OSError(f"ubrk_open failed with ICU error {errorCode.value}")
		wordCount = 0
		try:
			while self._next(iterator) != UBRK_DONE:
				if self._status(iterator) >= UBRK_WORD_NONE_LIMIT:
					wordCount += 1
		finally:
			self._close(iterator)
		return wordCount


def _findSymbolSuffix(library):
	if hasattr(library, "ubrk_open"):
		return ""
	for version in range(ICU_MAX_VERSION, ICU_MIN_VERSION - 1, -1):
		if hasattr(library, f"ubrk_open_{version}"):
			return f"_{version}"
	return None


def _loadIcuCounter():
	for libraryName in ICU_LIBRARY_NAMES:
		try:
			library = ctypes.CDLL(libraryName)
		except OSError as e:
			log.debug(f"ClipHistory: {libraryName} could not be loaded: {e}")
			continue
		suffix = _findSymbolSuffix(library)
		if suffix is None:
			log.warning(f"ClipHistory: {libraryName} has no word break functions")
			continue
		try:
			counter = _IcuWordCounter(library, suffix)
			thaiSampleCount = counter.count(THAI_SELF_TEST_TEXT)
		except (AttributeError, OSError) as e:
			log.warning(f"ClipHistory: ICU {libraryName} could not be used: {e}")
			continue
		if thaiSampleCount < 2:
			log.warning(
				f"ClipHistory: ICU {libraryName} has no Thai dictionary data, "
				"continuous scripts will not be split into words"
			)
		else:
			log.info(f"ClipHistory: ICU word counting ready through {libraryName}{' (' + suffix + ')' if suffix else ''}")
		return counter
	log.warning("ClipHistory: no usable ICU library found, word counting uses whitespace splitting")
	return None


def _getIcuCounter():
	global _icuCounter, _icuLoadAttempted
	if not _icuLoadAttempted:
		_icuLoadAttempted = True
		_icuCounter = _loadIcuCounter()
	return _icuCounter


def _countWordsBySpaces(text):
	return sum(1 for chunk in text.split() if any(ch.isalnum() for ch in chunk))


def countWords(text):
	if not text:
		return 0
	icuCounter = _getIcuCounter()
	if icuCounter is None:
		return _countWordsBySpaces(text)
	try:
		return icuCounter.count(text)
	except (OSError, ValueError) as e:
		log.warning(f"ClipHistory: ICU word count failed, using whitespace splitting: {e}")
		return _countWordsBySpaces(text)


def countCharacters(text):
	return len(text)
