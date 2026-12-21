![NVDA Logo](https://www.nvaccess.org/files/nvda/documentation/userGuide/images/nvda.ico)

# ClipHistory

Never lose a copied text again: a searchable, editable clipboard history built for NVDA.

**author:** chai chaimee

**url:** https://github.com/chaichaimee/ClipHistory

## Introduction

ClipHistory remembers everything you copy. Each time you copy text, it is saved automatically to a history list, so you can come back later and paste any earlier item instead of copying it again. Your history is stored on disk and is still there after NVDA restarts.

You open the history with a single key press, move through it with the arrow keys, and press Enter to paste the item straight into the window you were working in. You can search the list, pin the items you use most, give pinned items your own names, edit the text of any item, change the order of the list, and delete what you no longer need. NVDA announces each action, so you always know what happened.

## Hot Keys

### Global Hot Key

**Windows+V**

- Single Tap : Open the ClipHistory dialog
- Double Tap : Clear all items that are not pinned

### Inside the ClipHistory Dialog

**Enter**

Paste the selected item into the window you came from (or only load it to the clipboard, if the option "Enter key loads clipboard without pasting" is checked)

**Alt+L**

Load the selected item to the clipboard without pasting

**Alt+P**

Pin or unpin the selected item

**Alt+E**

Edit the selected item

**Shift+Up Arrow**

Move the selected item up

**Shift+Down Arrow**

Move the selected item down

**Delete**

Delete the selected item

**Alt+N**

Turn the "Show pin mark" option on or off

**Escape**

If the search box contains text, clear the search and return to the full list. Otherwise, close the dialog

**Applications key or Shift+F10**

Open the context menu of the selected item

## Features

### Automatic Clipboard History

ClipHistory watches the Windows clipboard in the background. Whenever you copy text, a new item is added to the top of the list. If the copied content also carries formatting (HTML), the formatting is stored with the text and restored when you paste. Some web pages place only formatted content on the clipboard, for example the "Copy" button of a code block. In that case the readable text is taken from it, so the item is still saved.

If you copy text that is already in the list, no duplicate is created. The existing item simply moves to the top and keeps its pin and its custom name.

The list holds up to 500 items. When it grows beyond that, the oldest items that are not pinned are removed first. Pinned items are never removed this way.

### Open the History and Paste

Press **Windows+V** once to open the Clip History dialog. The focus lands on the list, and the newest item is selected.

Example of pasting an earlier item:

1. Work in any text field, for example an email you are writing.
2. Press Windows+V once. The Clip History dialog opens.
3. Press Down Arrow until NVDA reads the item you want.
4. Press Enter. The dialog closes, the item is pasted into your email, and NVDA announces the item that was pasted.

Pasting also works in the rename box of File Explorer. If the rename box closes while the dialog is open, ClipHistory reopens it with F2 before pasting. If the window you came from cannot accept text, NVDA says "Cannot paste here. The item is on the clipboard", and you can paste it yourself with Control+V.

### Load to Clipboard Without Pasting

Press **Alt+L** on an item to place it on the clipboard without pasting it. The dialog closes and NVDA says "Loaded to clipboard". You can then paste it wherever you like with Control+V.

If you prefer this behavior for the Enter key as well, check the option **Enter key loads clipboard without pasting** in the dialog. The choice is remembered.

### Search

The **Search** box at the top of the dialog filters the list as you type. The search ignores upper and lower case, and it looks inside the text of every item. For pinned items it also looks at their custom name.

After you stop typing, NVDA announces the number of results, for example "3 matches", "1 match" or "No matches".

1. Open the dialog with Windows+V.
2. Move to the Search box and type part of the text you are looking for.
3. Listen for the number of matches, then move to the list and choose the item. Pressing Enter in the Search box acts on the selected item directly.
4. Press Escape to clear the search. NVDA says "Full list" and the whole history is shown again. Press Escape once more to close the dialog.

While a search is active, moving items up or down is turned off, because the hidden items would be swapped by mistake.

### Pin Items and Custom Names

Press **Alt+P** to pin the selected item, and press it again to unpin. NVDA says "Pinned" or "Unpinned". Pinned items survive the double-tap clear, so they are ideal for text you use again and again, such as an address, a signature or a standard reply.

A pinned item can also have a **display name**. When a pinned item has a name, the list shows the name instead of the full text, which makes long items quick to recognize. To give an item a name:

1. Select the item and press Alt+P to pin it.
2. Press Alt+E to edit it.
3. Type a name in the field **Display name (optional)**.
4. Press OK. Leave the field empty to remove the name.

The option **Show pin mark** (also toggled with Alt+N) adds the word "pin" after every pinned item in the list. Turn it off if you do not want to hear it.

### Count Display

For pinned items that have a custom name, ClipHistory can add the size of the text after the name, so you know how long the item is before you paste it. Choose the style in the **Count display** box of the dialog:

- **Character** : the name is followed by the number of characters, for example "Address 42 characters".
- **Word** : the name is followed by the number of words, for example "Address 7 words". Words are counted with the Windows text-breaking engine when it is available, which also works for languages that do not put spaces between words, such as Thai. If it is not available, words are counted by the spaces between them.
- **None** : only the name is shown.

The default is Character. The choice is remembered.

### Edit an Item

Press **Alt+E** to open the Edit Item window. It contains the text of the item in a multi-line box, with all the text already selected. Change the text and press OK. NVDA says "Item edited". Press Cancel to leave the item unchanged.

Editing replaces the text of the item with the new text. Any formatting that was stored with the original item is not kept.

### Reorder the List

Press **Shift+Up Arrow** or **Shift+Down Arrow** to move the selected item one place up or down. NVDA says "Moved up" or "Moved down". The new order is saved, so you can keep your most important items at the top.

When you paste or load an item that is not at the top, it is moved to the top of the list.

### Delete and Clear

Press **Delete** to remove the selected item. NVDA says "Deleted".

To clear many items at once, you have two ways:

1. Press Windows+V twice. All items that are not pinned are removed, and NVDA says how many were cleared, for example "Cleared 12 items". If there is nothing to remove, NVDA says "No items to clear".
2. Open the context menu in the dialog and choose **Clear All**. All items that are not pinned are removed, and NVDA says "Cleared all non-pinned items".

Both ways also empty the Windows clipboard itself, so the last copied text is not left behind. Pinned items are always kept.

### Context Menu

Open the context menu on an item with the Applications key or Shift+F10. The menu contains these commands in this order: Pin or Unpin, Move Up, Move Down, Edit, Delete, Clear All and Load to Clipboard. The shortcut keys are written next to the commands. Move Up and Move Down are not shown while a search is active. When the menu opens, the first command is selected automatically, so NVDA reads it at once.

### Quiet Pasting

While an item is being pasted, NVDA's speech is turned off for a short moment so that you do not hear the screen reader read out the whole pasted text or the window changes. When the paste is complete, speech is restored and NVDA announces the name of the pasted item (the custom name, or the first line of its text, up to 100 characters). Your previous speech mode is restored automatically.

### Your History Is Saved

The history, the pins and the custom names are saved automatically a moment after every change, and once more when NVDA exits. Your choices for **Show pin mark**, **Enter key loads clipboard without pasting** and **Count display** are also saved. Everything is kept in the NVDA user configuration folder, in the folder ChaiChaimee, then ClipHistory. A history file from an older version of the add-on is moved to this location automatically.

## Support Me

If this tool has made your life easier, consider fueling the next update with a small donation.

[![Support me](https://img.shields.io/badge/Donate-Support%20Me-blue?style=for-the-badge&logo=stripe)](https://buy.stripe.com/dRm9AU1xQ3Ds22N6VK1VK01)

Your support means the world. Let's build something great together

© 2026 Chai Chaimee NVDA Add-on Released under GNU GPL
