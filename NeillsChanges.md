Changes from 2026.12.1 by Neill Hadder:

- added feedback with sound effects. Sounds come from an online trove of very old operating system sounds.
- added more list-management context menu items and hotkeys that are active when the history list has focus
- pinned items are now indicated with a unicode pushpin character
- incremental clipboard feature added: double-tapping the clipHistory trigger gesture loads or pastes each successive history entry according to the dialog setting. Triple-tap resets the increment to the first entry.
- search now reports number of matches as they change
- manually release modifier keys before sending ctrl+v. Notepad++'s keyboard handler appeared to conflate the trigger gesture with the paste keystrokes, so that clipHistory would falsely report a completed paste. This happened when the incremental clipboard gesture was customized to include modifiers other than the Windows key and when an alt+p paste hotkey was experimentally implemented. Release of the modifier keys fixed it.
- now attempts to determine if focus in the target window can accept a paste action. Tests were developed against Word, Libre Office Writer, Notepad, Notepad++, Firefox, Chrome, Thunderbird, and File Explorer.
- the on_char function now uses a dictionary instead of if/elifs.

Issues:

- launch of the dialog seems a little sluggish.
- Braille.handler.messages ought to be added when loading the clipboard and when capturing duplicate items (e.g., "loaded", "item already in history"). The rest result in visible/tactile feedback already and benefited from sound.
- need to check that the pushpin character is properly represented in Braille
- NVDA speaks the history item twice after move item up/down
Files modified: clip.py, clipcore.py, __init__ (added attribution), .wav files
