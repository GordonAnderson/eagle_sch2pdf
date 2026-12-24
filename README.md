# eagle_sch2pdf

Convert EAGLE schematics (`.sch`) to PDF without EAGLE installed, and tidy up the text in your browser before you print.

Autodesk ended support for EAGLE in June 2026, but plenty of designs still live in its files. This tool reads the `.sch` file directly and draws it as a vector PDF, one page per sheet. Your `.sch` file is never modified.

## Features

- Draws parts, pins, pad numbers, nets, buses, junctions, net labels, notes, and drawing frames
- Follows EAGLE's text rotation, mirroring, alignment, and moved ("smashed") part names and values
- Shows or hides component values
- Browser-based text editor to:
  - move, rotate, and resize text
  - reword part names, values, net labels, and notes
  - hide text you don't want printed
  - add your own notes
- Remembers your text changes and applies them the next time you convert

## Requirements

- Python 3.8 or later
- [ReportLab](https://pypi.org/project/reportlab/)
- A web browser, for the text editor
- A schematic saved by EAGLE 6 or later (the XML format)

| Platform | Status |
|---|---|
| macOS | Main platform. Includes a double-click launcher. |
| Linux | The command line and text editor work. |
| Windows | Not supported yet. The date formatting in the title block code needs a fix first. |

## Install

```bash
git clone https://github.com/GordonAnderson/eagle_sch2pdf.git
cd eagle_sch2pdf
python3 -m pip install reportlab
```

If pip refuses with an "externally managed environment" message (common with Homebrew Python), use:

```bash
python3 -m pip install --user --break-system-packages reportlab
```

Keep all the files together in one folder. The launcher and the editor need the others next to them.

## Use it on a Mac

1. Double-click **Convert EAGLE Schematic to PDF.command**.
2. Choose your `.sch` file.
3. Choose **Convert** to go straight to PDF, or **Adjust text** to open the text editor first.
4. Choose whether to include component values.

The PDF is saved next to the schematic with the same name. An existing PDF of that name is overwritten.

If macOS blocks the launcher because it was downloaded, allow it under **System Settings > Privacy & Security**, or use the command line.

## Use it from the command line

```bash
python3 eagle_sch2pdf.py board.sch                  # writes board.pdf
python3 eagle_sch2pdf.py board.sch out.pdf          # choose the output name
python3 eagle_sch2pdf.py board.sch --values         # include component values
python3 eagle_sch2pdf.py board.sch --edit --values  # open the text editor
python3 eagle_sch2pdf.py board.sch --no-edits       # ignore saved text changes
```

Component values are left out unless you add `--values`.

## The text editor

The editor opens in your browser and shows the schematic as it will appear in the PDF.

| To do this | Do this |
|---|---|
| Move text | Drag it (hold **Alt** to ignore the grid) |
| Nudge text | Arrow keys (**Shift** for bigger steps, **Alt** for finer) |
| Rotate text | **R** |
| Edit text | Double-click it |
| Add a note | Double-click a blank spot, or press **N** and click |
| Hide text, or delete an added note | **Delete** |
| Select several | **Shift**-click, or **Shift**-drag a box around them |
| Pan and zoom | Drag a blank area; scroll wheel |
| Fit the sheet to the window | **F** |
| Undo | **Cmd+Z** or **Ctrl+Z** |
| Save | **Save PDF**, or **Cmd+S** / **Ctrl+S** |

The side panel sets text size and direction, and lists everything you have reworded or hidden so you can review or restore it.

Leave the terminal window open while you work, and close the browser page when you are done. The editor runs only on your own computer and needs no internet connection.

### Where changes are saved

Your changes go in a small file next to the schematic: `board.sch` gets `board.textpos.json`. The tool reads it automatically on every later conversion.

- Keep the two files together. If you rename or move the schematic, do the same with the `.textpos.json` file.
- To start over, delete the `.textpos.json` file.
- The PDF is standalone, so you can share it without the other files.

### Rewording changes only the PDF

If you change a value from `10K` to `12K` in the editor, the PDF shows `12K` but the schematic and any BOM made from it still say `10K`. The editor marks these differences.

If the schematic's own text changes later, the schematic wins and the tool tells you the rewording was not used. It also lists saved changes for parts or labels that no longer exist.

## Known limitations

- The output is not pixel-identical to EAGLE's own. Text uses Helvetica and is drawn slightly taller for legibility. Check important drawings against the original design.
- Not drawn: filled polygons in symbols, bus labels, and part attributes other than name and value.
- Filled rectangles are drawn as outlines.
- Pin names, pad numbers, and title block text can't be moved or edited.
- Schematics only. Board files (`.brd`) and the binary files from EAGLE 5 and earlier are not supported. You can convert old files by opening and saving them in EAGLE 6 or later.

## Files

| File | Purpose |
|---|---|
| `eagle_sch2pdf.py` | Reads the schematic and writes the PDF |
| `text_editor.py`, `text_editor.html` | The browser text editor |
| `text_edits.py` | Reads, checks, and applies saved text changes |
| `Convert EAGLE Schematic to PDF.command` | Double-click launcher for macOS |

## Reporting problems

Please open an issue with the error message, and a small `.sch` file that shows the problem if you can share one.

## Author

Gordon Anderson, [GAA Custom Electronics, LLC](https://gaacustom.com)

EAGLE is a trademark of Autodesk, Inc. This project is not affiliated with or endorsed by Autodesk.
