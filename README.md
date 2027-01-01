# Comic Processing Tool

A Windows utility for batch processing comic archives (CBZ/CBR) — remove pages, convert formats, update metadata, and rename files.

---

## Features

### Page Remover
| Feature | Description |
|---------|-------------|
| **Smart Page Deletion** | Remove first page, last page, last 2 pages, or all. Uses image similarity matching (SSIM) so minor compression differences won’t falsely flag pages. Default SSIM threshold is 0.9. |
| **Force Sequential Renumbering** | Optionally re-number pages on every file even when no target image is found, so all files in a folder end up with consistent sequential numbering. |
| **Detailed Completion Summary** | Dialog breaks down changes by “Image removal (pages renumbered if needed)” vs “Renumbered only (no image match)” so you know exactly what changed. |
| **Auto-Convert CBR → CBZ** | Optional automatic conversion before processing. |
| **Auto-update ComicInfo** | Corrects `<PageCount>` whenever pages are removed. |
| **File Format Support** | Works with JPG, PNG, and GIF inside archives. |

### Bulk Rename
| Feature | Description |
|---------|-------------|
| **Filename → Metadata** | Pull series, volume, issue, and title from filenames and write them to ComicInfo.xml. |
| **Standard Patterns** | Handles decimal issues (e.g., 023.1), annuals/special tags (e.g., SP2015 → Annual 2015), and alphabetic suffixes (e.g., 054.LR). |
| **Windows Suffix Stripping** | Removes common Windows suffixes like `- Copy` or `- Copy (5)`. |
| **CBR Support** | Renames `.cbr` files in addition to `.cbz` files, preserving the original extension. |
| **Year Extraction** | Correctly extracts year from tags like `(2023 Series)` or `(2023)` when "Include year" is checked. |
| **Preview First** | See exactly what will be renamed before applying changes. |
| **Tag and Apply** | Select which files to rename and apply all changes in one go. |

### Metadata Editor
| Feature | Description |
|---------|-------------|
| **Respects Existing Data** | Tags already in ComicInfo.xml are kept; filename metadata only fills in what’s missing. |
| **Error Resilient** | Skips malformed XML files instead of crashing. |
| **Remove Mode** | Optionally strip ComicInfo.xml from all selected archives. |

### General Improvements
| Feature | Description |
|---------|-------------|
| **Safety First** | Keeps a `.bak` backup before modifying any archive. On failure, the backup is restored. A new archive replaces the old one only after it’s verified valid. |
| **Crash Recovery** | Cleans up temporary files even if the program crashes or shuts down. |
| **Logging** | Persistent log file with automatic rotation so you can debug issues later. |
| **Cancel at Any Time** | Stop batch operations mid-way without corrupting data. |
| **Per-File Progress** | Real-time updates on how many files are processed, skipped, or failed. |
| **New Output Folder** | Optionally send processed files to a new directory instead of overwriting originals. |

---

## System Requirements

- **Windows**
- **UnRAR.exe** (required for CBR support)
  - Download from [RARLAB](https://www.rarlab.com/rar_add.htm)
  - Place `UnRAR.exe` in the same directory as the script, or add it to your PATH

---

## Installation

1. Clone the repo:

   ```bash
   git clone https://github.com/jgutierrezCSUC/scanner-remover-comics
   ```

2. Install Python dependencies:

   ```bash
   pip install Pillow numpy scikit-image rarfile
   ```

3. Place `UnRAR.exe` in the project folder.

---

## How to Use

1. **Launch the app:**

   ```bash
   python main_program.py
   ```

2. **Page Remover:** Select the comics folder and target images folder, choose what to remove, then hit **START**.

3. **Bulk Rename:** Pick comic files or a folder, preview the changes, then **APPLY**.

4. **Metadata Editor:** Select comics to edit, choose **Add/Update** or **Remove**, then click **START** and wait for the summary popup.

---

## Downloads

**Binary:** [Windows EXE release](https://github.com/jgutierrezCSUC/scanner-remover-comics/releases)

*Requires `UnRAR.exe` in the same directory for CBR support.*