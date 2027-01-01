import os
import io
import sys
import shutil
import zipfile
import logging
import logging.handlers
import customtkinter as ctk
import tkinter as tk
from tkinter import filedialog, messagebox

# --- NEW: Imports for multithreading ---
import threading
import queue
import atexit

import xml.etree.ElementTree as ET
from PIL import Image
import numpy as np
from skimage.metrics import structural_similarity as ssim

# --- Import our custom logic modules ---
import converter_logic
import metadata_logic
import archive_utils
import rename_logic


# ===================================================================
# CORE IMAGE AND COMIC PROCESSING FUNCTIONS
# ===================================================================

def compare_images_in_memory(image_bytes_1, image_bytes_2):
    try:
        image1 = Image.open(io.BytesIO(image_bytes_1)).convert('L')
        image2 = Image.open(io.BytesIO(image_bytes_2)).convert('L')
        if image1.size != image2.size:
            image2 = image2.resize(image1.size)
        img1_array = np.array(image1)
        img2_array = np.array(image2)
        similarity_index, _ = ssim(img1_array, img2_array, full=True)
        return similarity_index
    except Exception as e:
        logging.error(f"Failed to compare images in memory: {e}")
        return 0.0


def find_pages_to_remove(cbz_path, target_image_data, options, ssim_threshold=0.7):
    pages_to_remove = []
    try:
        with zipfile.ZipFile(cbz_path, 'r') as archive:
            image_files = sorted([
                f for f in archive.namelist()
                if f.lower().endswith(('.jpg', '.jpeg', '.png', '.gif'))
            ])
            if not image_files:
                logging.warning(f"No image files found in {os.path.basename(cbz_path)}")
                return [], 0

            total_page_count = len(image_files)
            pages_to_check_set = set()
            if "all" in options:
                pages_to_check_set.update(image_files)
            else:
                if "first" in options:
                    pages_to_check_set.add(image_files[0])
                if "last_2" in options:
                    if len(image_files) >= 2:
                        pages_to_check_set.update(image_files[-2:])
                    elif image_files:
                        pages_to_check_set.add(image_files[-1])
                elif "last" in options:
                    pages_to_check_set.add(image_files[-1])

            for page_filename in pages_to_check_set:
                comic_page_data = archive.read(page_filename)
                for target_data in target_image_data:
                    similarity = compare_images_in_memory(comic_page_data, target_data)
                    if similarity >= ssim_threshold:
                        logging.info(f"MATCH FOUND: '{page_filename}' (Similarity: {similarity:.2f}).")
                        pages_to_remove.append(page_filename)
                        break
        return pages_to_remove, total_page_count
    except zipfile.BadZipFile:
        logging.error(f"Could not open {os.path.basename(cbz_path)}: Bad ZIP file.")
        return [], 0
    except Exception as e:
        logging.error(f"Error scanning {os.path.basename(cbz_path)}: {e}")
        return [], 0


def update_comic_info(comic_info_bytes, pages_removed_count, original_page_count):
    # Strip XML namespaces so .find() works on namespaced ComicInfo.xml files
    if comic_info_bytes is None:
        logging.warning("No existing ComicInfo.xml; creating fresh one.")
        root = ET.Element('ComicInfo')
    else:
        try:
            root = metadata_logic._strip_namespace_from_xml(comic_info_bytes)
        except ET.ParseError:
            logging.warning("Malformed ComicInfo.xml; starting fresh.")
            root = ET.Element('ComicInfo')
    tree = ET.ElementTree(root)
    page_count_elem = root.find('.//PageCount')
    if page_count_elem is None:
        page_count_elem = ET.SubElement(root, 'PageCount')
    new_page_count = original_page_count - pages_removed_count
    page_count_elem.text = str(new_page_count)
    logging.info(f"Updating page count from {original_page_count} to {new_page_count}.")
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def _is_sequentially_numbered(files):
    """Check if files are already named sequentially like 001.ext, 002.ext, ..."""
    import re
    nums = []
    for f in files:
        base = os.path.splitext(f)[0]
        m = re.match(r'^(\d+)$', base)
        if m:
            nums.append(int(m.group(1)))
        else:
            return False
    if not nums:
        return True
    return nums == list(range(1, len(nums) + 1))


def rebuild_cbz_archive(cbz_path, files_to_remove, original_page_count, dest_path=None):
    """
    Rebuild a CBZ archive removing specified pages, with optional output to a new folder.

    Args:
        cbz_path:          Source CBZ path.
        files_to_remove:   List of image filenames to remove.
        original_page_count: Original page count (for ComicInfo.xml PageCount update).
        dest_path:         Optional destination path. If None, overwrites cbz_path in place.

    Returns:
        True on success, False on failure.
    """
    if dest_path is None:
        dest_path = cbz_path

    def process_entries(source_zip, target_zip):
        original_image_files = sorted([
            f for f in source_zip.namelist()
            if f.lower().endswith(('.jpg', '.jpeg', '.png', '.gif'))
        ])
        files_to_keep = [f for f in original_image_files if f not in files_to_remove]

        renumbering_needed = not _is_sequentially_numbered(files_to_keep)

        if renumbering_needed:
            logging.info("Renumbering pages for sequential order...")
            for i, old_filename in enumerate(files_to_keep, 1):
                _, extension = os.path.splitext(old_filename)
                new_filename = f"{i:03d}{extension}"
                target_zip.writestr(new_filename, source_zip.read(old_filename))
        else:
            logging.info("Copying remaining pages without renumbering...")
            for filename in files_to_keep:
                target_zip.writestr(filename, source_zip.read(filename))

        for item in source_zip.infolist():
            if not item.filename.lower().endswith(('.jpg', '.jpeg', '.png', '.gif', 'comicinfo.xml')):
                target_zip.writestr(item, source_zip.read(item.filename))

    def update_comic_info_cb(comic_info_bytes):
        return update_comic_info(comic_info_bytes, len(files_to_remove), original_page_count)

    success, _message = archive_utils.rebuild_archive(
        cbz_path, dest_path, process_entries, comic_info_update_callback=update_comic_info_cb
    )

    if success:
        logging.info("Successfully rebuilt %s." % os.path.basename(dest_path))
    return success



# ===================================================================
# THREADING AND QUEUE MANAGEMENT
# ===================================================================

class QueueHandler(logging.Handler):
    def __init__(self, log_queue):
        super().__init__()
        self.log_queue = log_queue

    def emit(self, record):
        self.log_queue.put(self.format(record))




# --- Temp file/directory registry for crash-safe cleanup ---
_temp_cleanup_paths = set()
_temp_cleanup_lock = threading.Lock()

def _register_temp(path, is_dir=False):
    with _temp_cleanup_lock:
        _temp_cleanup_paths.add((os.path.abspath(path), is_dir))

def _cleanup_registered_temps():
    with _temp_cleanup_lock:
        entries = list(_temp_cleanup_paths)
        _temp_cleanup_paths.clear()
    for path, is_dir in entries:
        try:
            if is_dir:
                shutil.rmtree(path, ignore_errors=True)
            elif os.path.exists(path):
                os.remove(path)
        except Exception:
            pass

atexit.register(_cleanup_registered_temps)

def process_queue():
    try:
        message = log_queue.get_nowait()

        # GUI dialog requests from worker threads: (dialog_type, title, message)
        if isinstance(message, tuple) and len(message) == 3:
            dialog_type, title, text = message
            if dialog_type == "showinfo":
                messagebox.showinfo(title, text)
            elif dialog_type == "showerror":
                messagebox.showerror(title, text)
            elif dialog_type == "showwarning":
                messagebox.showwarning(title, text)
        elif isinstance(message, tuple) and len(message) == 2 and message[0] == "progress":
            _, current, total = message
            if total and total > 0:
                progress_var.set((current / total) * 100)
        elif message == "__TASK_COMPLETE__":
            progress_var.set(0)
            for btn in action_buttons:
                btn.configure(state="normal")
        else:
            output_text.configure(state="normal")
            output_text.insert("end", message + "\n")
            output_text.configure(state="disabled")
            output_text.see("end")

    except queue.Empty:
        pass
    finally:
        root.after(100, process_queue)


def start_threaded_task(task_function, *args):
    for btn in action_buttons:
        if btn:
            btn.configure(state="disabled")

    def task_wrapper():
        try:
            task_function(*args)
        except BaseException as e:
            logging.error(f"A critical error occurred in the worker thread: {e}")
        finally:
            _cleanup_registered_temps()
            log_queue.put("__TASK_COMPLETE__")

    thread = threading.Thread(target=task_wrapper)
    thread.daemon = True
    thread.start()


# ===================================================================
# PAGE REMOVAL TAB
# ===================================================================

def page_removal_logic(directory, target_image_paths, selected_options, convert_cbr_option, cancel_var, ssim_threshold, output_dir=None, force_renumber=False):
    """The actual processing logic, designed to be run on a worker thread."""
    image_modified_files = []
    renumbered_files = []
    already_converted = set()
    try:
        target_image_data = [open(p, 'rb').read() for p in target_image_paths]
    except Exception as e:
        logging.error(f"Fatal Error: Failed to read target images: {e}")
        return

    # Pre-collect candidate files so we can report per-file progress.
    candidates = []
    for dirpath, _, filenames in os.walk(directory):
        for filename in filenames:
            file_path = os.path.join(dirpath, filename)
            if filename.lower().endswith('.cbr') and convert_cbr_option:
                candidates.append(file_path)
            elif filename.lower().endswith('.cbz'):
                candidates.append(file_path)

    total = len(candidates)
    current = 0

    for file_path in candidates:
        current += 1
        log_queue.put(("progress", current, total))

        if cancel_var.get():
            logging.info("Cancellation requested. Stopping page removal.")
            log_queue.put(("showinfo", "Cancelled", "Page removal was cancelled by the user."))
            return

        filename = os.path.basename(file_path)
        was_just_converted = False

        if filename.lower().endswith('.cbr'):
            logging.info(f"Found CBR: '{filename}'. Converting...")
            new_cbz_path = converter_logic.convert_single_cbr_to_cbz(file_path)
            if new_cbz_path:
                file_path = new_cbz_path
                already_converted.add(file_path)
                was_just_converted = True
                logging.info(f"Converted. Now processing '{os.path.basename(file_path)}'.")
            else:
                logging.error(f"Failed to convert '{filename}'. Skipping.")
                continue

        # Skip CBZs that were just converted from CBR in this same walk (3.1).
        # But do NOT skip the one we just converted in this iteration — process it.
        if file_path in already_converted and not was_just_converted:
            logging.info(f"Skipping newly converted CBZ (already processed): {os.path.basename(file_path)}")
            continue

        pages, count = find_pages_to_remove(file_path, target_image_data, selected_options, ssim_threshold)
        if pages:
            # Determine destination: output folder if specified, else in-place
            if output_dir:
                rel_path = os.path.relpath(file_path, directory)
                dest_path = os.path.join(output_dir, rel_path)
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            else:
                dest_path = None
            if rebuild_cbz_archive(file_path, pages, count, dest_path=dest_path):
                image_modified_files.append(dest_path or file_path)
        elif force_renumber:
            # Force sequential renumbering even when no images matched.
            # Check if pages are already sequential before doing any work.
            with zipfile.ZipFile(file_path, 'r') as archive:
                image_files = sorted([
                    f for f in archive.namelist()
                    if f.lower().endswith(('.jpg', '.jpeg', '.png', '.gif'))
                ])
            if not _is_sequentially_numbered(image_files):
                logging.info(f"{os.path.basename(file_path)} pages not sequential; renumbering.")
                if output_dir:
                    rel_path = os.path.relpath(file_path, directory)
                    dest_path = os.path.join(output_dir, rel_path)
                    os.makedirs(os.path.dirname(dest_path), exist_ok=True)
                else:
                    dest_path = None
                if rebuild_cbz_archive(file_path, [], count, dest_path=dest_path):
                    renumbered_files.append(dest_path or file_path)
            else:
                logging.info(f"{os.path.basename(file_path)} pages already sequential. No changes.")
        else:
            logging.info(f"No matches in {os.path.basename(file_path)}. No changes.")

    logging.info("\n--- Page Removal Complete ---")
    logging.info(f"Successfully modified {len(image_modified_files)} files (image removal) + {len(renumbered_files)} files (renumbered).")
    total_modified = len(image_modified_files) + len(renumbered_files)
    summary = f"Processing completed.\n\nModified: {total_modified} file(s) total"
    if image_modified_files:
        summary += f"\n  - Image removal (pages renumbered if needed): {len(image_modified_files)}"
    if renumbered_files:
        summary += f"\n  - Renumbered only (no image match): {len(renumbered_files)}"
    summary += f"\n\nSkipped: {total - total_modified} file(s)"
    log_queue.put(("showinfo", "Success", summary))


def start_page_removal_task():
    """This function runs on the main thread. It gathers GUI inputs and starts the worker thread."""
    directory_path = entry_directory.get()
    target_image_folder = entry_image.get()
    output_folder = entry_output.get()
    selected_options = [opt for var, opt in [(first_var, "first"), (last_var, "last"), (all_var, "all"), (last_2_var, "last_2")] if var.get()]
    convert_cbr = bool(convert_cbr_var.get())

    if not selected_options:
        messagebox.showerror("Error", "Please select at least one scan option.")
        return
    if not os.path.isdir(directory_path):
        messagebox.showerror("Error", "Please select a valid comic directory.")
        return
    if not os.path.isdir(target_image_folder):
        messagebox.showerror("Error", "Please select a valid target image folder.")
        return
    if output_folder and not os.path.isdir(output_folder):
        messagebox.showerror("Error", "Please select a valid output folder.")
        return
    target_images = [os.path.join(target_image_folder, f) for f in os.listdir(target_image_folder) if f.lower().endswith(('.jpg', '.png', '.gif', '.jpeg'))]
    if not target_images:
        messagebox.showerror("Error", "No valid images in target folder.")
        return

    cancel_var.set(False)
    logging.info("--- Starting Page Removal Process ---")
    start_threaded_task(page_removal_logic, directory_path, target_images, selected_options, convert_cbr, cancel_var, ssim_var.get(), output_folder, force_renumber_var.get())


# ===================================================================
# CONVERTER TAB
# ===================================================================

def conversion_logic(files_to_convert):
    """The actual processing logic, designed to be run on a worker thread."""
    logging.info("--- Starting CBR to CBZ Conversion Process ---")
    success_count = 0
    total_count = len(files_to_convert)
    for cbr_path in files_to_convert:
        if converter_logic.convert_single_cbr_to_cbz(cbr_path):
            success_count += 1
    logging.info("\n--- Conversion Complete ---")
    logging.info(f"Successfully converted {success_count} of {total_count} file(s).")
    log_queue.put(("showinfo", "Success", f"Conversion completed.\nConverted {success_count} file(s)."))


def start_conversion_task():
    """This function runs on the main thread. It gathers GUI inputs and starts the worker thread."""
    files_to_convert = list(_cbr_list_items)
    if not files_to_convert:
        messagebox.showwarning("Warning", "No CBR files are listed to convert.")
        return
    start_threaded_task(conversion_logic, files_to_convert)


# ===================================================================
# METADATA TAB
# ===================================================================

def metadata_processing_logic(files_to_process, mode):
    """The actual processing logic, designed to be run on a worker thread."""
    logging.info(f"--- Starting Metadata Process (Mode: {mode.upper()}) ---")
    changed_files, skipped_files, failed_files = [], [], []
    total_count = len(files_to_process)
    for cbz_path in files_to_process:
        filename = os.path.basename(cbz_path)
        logging.info(f"Processing: {filename}")
        status, message = metadata_logic.process_comic_metadata(cbz_path, mode)
        logging.info(f"  -> Status: {message}")
        if status.startswith('SUCCESS'):
            changed_files.append(filename)
        elif status.startswith('SKIPPED'):
            skipped_files.append(filename)
        else:
            failed_files.append(filename)

    logging.info("\n--- Metadata Processing Complete ---")
    summary = f"Processing completed.\n\nFiles changed: {len(changed_files)}"
    if skipped_files:
        summary += f"\nSkipped: {len(skipped_files)} (Already had metadata, no ComicInfo to remove OR unparseable filename)"
    if failed_files:
        logging.warning(f"Failed to process: {len(failed_files)} file(s).")
        logging.warning("--- Unsuccessful Files ---")
        for f in failed_files:
            logging.warning(f"  - {f}")
        summary += f"\nFailed: {len(failed_files)}\n\nSee log for details."
    log_queue.put(("showinfo", "Processing Complete", summary))


def start_metadata_task():
    """This function runs on the main thread. It gathers GUI inputs and starts the worker thread."""
    files_to_process = list(_cbz_list_items)
    if not files_to_process:
        messagebox.showwarning("Warning", "No CBZ files are listed to process.")
        return
    mode = metadata_mode_var.get()
    start_threaded_task(metadata_processing_logic, files_to_process, mode)


# ===================================================================
# BULK RENAME TAB
# ===================================================================

# Store checkbox vars mapped to their rename entries so APPLY knows what to rename
_rename_checkbox_vars = []  # list of (BooleanVar, entry_dict)
_rename_states = {}  # old_path -> 'normal' | 'renamed' | 'failed' | 'skipped'

def rename_preview_worker(
    directory: str,
    include_volume: bool,
    include_hash: bool,
    zero_pad_issue: bool,
    include_year: bool,
) -> None:
    """Worker thread: generates rename preview entries and populates UI with checkboxes."""
    logging.info("--- Starting Bulk Rename Preview ---")
    entries = rename_logic.preview_renames(
        directory,
        include_volume=include_volume,
        include_hash=include_hash,
        zero_pad_issue=zero_pad_issue,
        include_year=include_year,
    )

    # Populate the rename preview scroll frame with checkboxes (thread-safe via root.after)
    def _fill_preview():
        for widget in rename_scroll_frame.winfo_children():
            widget.destroy()
        _rename_checkbox_vars.clear()
        _rename_checkbox_widgets.clear()
        _rename_states.clear()

        # Detect duplicate target names (conflict detection)
        target_names = [e['new_name'] for e in entries if e['new_name']]
        from collections import Counter
        dup_targets = {name for name, count in Counter(target_names).items() if count > 1}

        for entry in entries:
            old_name = entry['old_name']
            new_name = entry['new_name'] or ''
            skip_reason = entry['skip_reason'] or ''
            would_change = entry['would_change']

            if skip_reason:
                label_text = f"SKIP  {old_name} -> {new_name}  ({skip_reason})"
                fg_color = "#9E9E9E"  # gray for skipped
            elif not would_change:
                label_text = f"SAME  {old_name} -> {new_name}"
                fg_color = "#9E9E9E"  # gray for unchanged
            elif new_name in dup_targets:
                label_text = f"CONFLICT  {old_name} -> {new_name}  (duplicate target)"
                fg_color = "#FF5252"  # red for conflicts
            else:
                label_text = f"RENAME {old_name} -> {new_name}"
                fg_color = "#7B1FA2"  # purple for rename

            var = ctk.BooleanVar(value=would_change and new_name not in dup_targets)
            chk = ctk.CTkCheckBox(
                rename_scroll_frame,
                text=label_text,
                variable=var,
                font=FONT_LOG,
                text_color=fg_color,
            )
            chk.pack(anchor="w", padx=4, pady=1)
            _rename_checkbox_vars.append((var, entry))
            _rename_checkbox_widgets.append((chk, var, entry))
            _rename_states[entry['old_path']] = 'normal'

        _update_selection_count()

        # Swap buttons: hide PREVIEW, show APPLY
        preview_btn.pack_forget()
        apply_btn.pack(pady=(0, PAD_Y), fill='x')
        logging.info(f"Preview complete. {len(entries)} file(s) listed. Check the ones you want to rename, then click APPLY SELECTED.")

    root.after(0, _fill_preview)


def apply_rename_worker(cancel_var) -> None:
    """Worker thread: applies renames for only the checked preview entries."""
    logging.info("--- Starting Bulk Rename Apply ---")

    checked_entries = [entry for var, entry in _rename_checkbox_vars if var.get()]

    if not checked_entries:
        log_queue.put(("showinfo", "Nothing Selected", "No files were selected for renaming."))
        log_queue.put("__TASK_COMPLETE__")
        return

    def cancel_check():
        return cancel_var.get()

    renamed, skipped, messages = rename_logic.apply_renames(checked_entries, cancel_check=cancel_check)

    for msg in messages:
        logging.info(msg)

    logging.info(f"\n--- Bulk Rename Complete ---")
    logging.info(f"Renamed: {renamed}, Skipped: {skipped}, Total selected: {len(checked_entries)}")

    # Update visual states after apply
    for var, entry in _rename_checkbox_vars:
        if var.get():
            if entry['old_name'] in [m.split(' ', 1)[1].split(' -> ')[0] if ' -> ' in m else '' for m in messages if m.startswith('RENAMED')]:
                _rename_states[entry['old_path']] = 'renamed'
            elif entry['skip_reason']:
                _rename_states[entry['old_path']] = 'skipped'
            else:
                _rename_states[entry['old_path']] = 'failed'

    log_queue.put(("showinfo", "Bulk Rename Complete",
                   f"Renamed {renamed} file(s).\nSkipped {skipped} file(s).\nTotal selected: {len(checked_entries)} file(s).\n\nRefreshing preview to show updated folder..."))

    # Auto-refresh preview so it reflects the current folder state
    refresh_rename_preview_from_ui()



def start_rename_preview() -> None:
    """Gather inputs and start the preview worker thread."""
    directory_path = entry_directory_rename.get()
    if not os.path.isdir(directory_path):
        messagebox.showerror("Error", "Please select a valid comic directory.")
        return

    cancel_var.set(False)
    # Clear any previous preview
    for widget in rename_scroll_frame.winfo_children():
        widget.destroy()
    _rename_checkbox_vars.clear()

    logging.info("--- Starting Bulk Rename Preview ---")
    start_threaded_task(
        rename_preview_worker,
        directory_path,
        rename_include_vol_var.get(),
        rename_include_hash_var.get(),
        rename_zero_pad_var.get(),
        rename_include_year_var.get(),
    )


def start_rename_apply() -> None:
    """Start the apply worker thread for checked preview entries."""
    if not _rename_checkbox_vars:
        messagebox.showwarning("Warning", "No preview has been generated yet. Click PREVIEW first.")
        return

    checked_count = sum(1 for var, _ in _rename_checkbox_vars if var.get())
    if checked_count == 0:
        messagebox.showwarning("Warning", "No files are selected. Check the files you want to rename.")
        return

    start_threaded_task(apply_rename_worker, cancel_var)


# ===================================================================
# GUI HELPER FUNCTIONS
# ===================================================================

# Internal lists backing the CTk scrollable file lists
_cbr_list_items = []
_cbz_list_items = []
_rename_list_items = []


def select_directory_main_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory.delete(0, "end")
        entry_directory.insert(0, directory)


def select_image_folder():
    directory = filedialog.askdirectory()
    if directory:
        entry_image.delete(0, "end")
        entry_image.insert(0, directory)


def select_output_folder():
    directory = filedialog.askdirectory()
    if directory:
        entry_output.delete(0, "end")
        entry_output.insert(0, directory)


def validate_checkboxes(*args):
    if all_var.get():
        first_check.configure(state="disabled")
        first_var.set(0)
        last_check.configure(state="disabled")
        last_var.set(0)
        last_2_check.configure(state="disabled")
        last_2_var.set(0)
    else:
        first_check.configure(state="normal")
        last_check.configure(state="normal")
        last_2_check.configure(state="normal")


def on_first_last_checked(*args):
    if first_var.get() or last_var.get():
        if all_var.get():
            all_var.set(0)
    if last_var.get() and last_2_var.get():
        last_2_var.set(0)


def on_last_2_checked(*args):
    if last_2_var.get():
        if all_var.get():
            all_var.set(0)
        if last_var.get():
            last_var.set(0)


def select_directory_converter_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory_converter.delete(0, "end")
        entry_directory_converter.insert(0, directory)
        populate_cbr_list(directory)


def populate_cbr_list(directory):
    global _cbr_list_items
    _cbr_list_items.clear()
    for widget in cbr_scroll_frame.winfo_children():
        widget.destroy()

    logging.info(f"[Converter] Scanning '{directory}' for .cbr files...")
    cbr_files_found = []
    for dirpath, _, filenames in os.walk(directory):
        for filename in filenames:
            if filename.lower().endswith('.cbr'):
                cbr_files_found.append(os.path.join(dirpath, filename))

    if cbr_files_found:
        for file_path in sorted(cbr_files_found):
            _cbr_list_items.append(file_path)
            ctk.CTkLabel(cbr_scroll_frame, text=file_path, anchor="w").pack(fill="x", padx=4, pady=1)
        logging.info(f"[Converter] Found {len(cbr_files_found)} .cbr file(s). Ready to convert.")
    else:
        logging.info("[Converter] No .cbr files found in the selected directory.")


def select_directory_metadata_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory_metadata.delete(0, "end")
        entry_directory_metadata.insert(0, directory)
        _cbz_list_items.clear()
        for widget in cbz_scroll_frame.winfo_children():
            widget.destroy()
        logging.info(f"[Metadata] Scanning '{directory}' for .cbz files...")
        cbz_files = [os.path.join(directory, f) for f in os.listdir(directory) if f.lower().endswith('.cbz')]
        if cbz_files:
            for f in sorted(cbz_files):
                _cbz_list_items.append(f)
                ctk.CTkLabel(cbz_scroll_frame, text=f, anchor="w").pack(fill="x", padx=4, pady=1)
            logging.info(f"[Metadata] Found {len(cbz_files)} file(s).")
        else:
            logging.info("[Metadata] No .cbz files found.")


def select_directory_rename_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory_rename.delete(0, "end")
        entry_directory_rename.insert(0, directory)
        # Auto-clear old preview when loading a new library
        for widget in rename_scroll_frame.winfo_children():
            widget.destroy()
        _rename_checkbox_vars.clear()
        _rename_checkbox_widgets.clear()
        _rename_states.clear()
        _rename_selection_count.configure(text="")
        _filter_var.set("All")
        preview_btn.pack(pady=(0, PAD_Y), fill='x')
        apply_btn.pack_forget()


# ===================================================================
# GUI SETUP
# ===================================================================

FONT_BODY = ("Segoe UI", 11)
FONT_HEADER = ("Segoe UI", 12, "bold")
FONT_BUTTON = ("Segoe UI", 12, "bold")
FONT_LOG = ("Consolas", 10)

PAD_X = 20
PAD_Y = 12

ctk.set_appearance_mode("system")
ctk.set_default_color_theme("blue")

root = ctk.CTk()
root.title("Comic Processing Tool v4.0 (Threaded)")
root.geometry("950x800")

# --- Setup Main Logger to use the Queue ---
log_queue = queue.Queue()
logger = logging.getLogger()
logger.setLevel(logging.INFO)
logger.handlers.clear()
logger.addHandler(QueueHandler(log_queue))

# Persistent file logging with rotation (5 MB per file, keep 3 backups)
log_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'comic_processing.log')
file_handler = logging.handlers.RotatingFileHandler(
    log_file, maxBytes=5 * 1024 * 1024, backupCount=3, encoding='utf-8'
)
file_handler.setFormatter(logging.Formatter('%(asctime)s %(levelname)s %(message)s'))
logger.addHandler(file_handler)

# --- Appearance mode toggle (top-right) ---
_mode_frame = ctk.CTkFrame(root, fg_color="transparent")
_mode_frame.pack(anchor="ne", padx=12, pady=(4, 0))

ctk.CTkLabel(_mode_frame, text="Theme:", font=FONT_BODY).pack(side=tk.LEFT, padx=(0, 6))

def _set_theme(mode: str):
    ctk.set_appearance_mode(mode)

ctk.CTkButton(_mode_frame, text="Light", width=70, command=lambda: _set_theme("light")).pack(side=tk.LEFT, padx=2)
ctk.CTkButton(_mode_frame, text="Dark", width=70, command=lambda: _set_theme("dark")).pack(side=tk.LEFT, padx=2)
ctk.CTkButton(_mode_frame, text="System", width=70, command=lambda: _set_theme("system")).pack(side=tk.LEFT, padx=2)
ctk.CTkButton(_mode_frame, text="☕", width=42, fg_color="#BF3CEF", hover_color="#BF3CEF", command=lambda: __import__('webbrowser').open("https://buymeacoffee.com/jgutierrez")).pack(side=tk.LEFT, padx=2)

# --- Create Tab Control ---
tabview = ctk.CTkTabview(root)
tabview.pack(fill="x", padx=50, pady=(8, 4))

page_remover_tab = tabview.add("Page Remover")
converter_tab = tabview.add("CBR to CBZ Converter")
metadata_tab = tabview.add("Metadata Editor")
rename_tab = tabview.add("Bulk Rename")

# --- Global Log Output Frame ---
log_frame = ctk.CTkFrame(root)
log_frame.pack(fill=tk.BOTH, expand=True, padx=16, pady=(0, 16))

log_label = ctk.CTkLabel(log_frame, text="Log Output", font=FONT_HEADER)
log_label.pack(anchor="w", padx=10, pady=(10, 4))

output_text = ctk.CTkTextbox(log_frame, font=FONT_LOG, state="disabled")
output_text.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))

# ===================================================================
# BUILD EACH TAB'S WIDGETS
# ===================================================================

# --- TAB 1: PAGE REMOVER ---
page_remover_tab.grid_columnconfigure(0, weight=1)
page_remover_tab.grid_columnconfigure(1, weight=1)

main_left_frame = ctk.CTkFrame(page_remover_tab, fg_color="transparent")
main_left_frame.grid(row=0, column=0, sticky="nsew", padx=(0, PAD_X // 2), pady=PAD_Y)
main_right_frame = ctk.CTkFrame(page_remover_tab, border_width=1)
main_right_frame.grid(row=0, column=1, sticky="nsew", padx=(PAD_X // 2, 0), pady=PAD_Y)
main_right_frame.grid_columnconfigure(0, weight=1)
main_right_frame.grid_rowconfigure(1, weight=1)

ctk.CTkLabel(main_right_frame, text="Modified Files", font=FONT_HEADER).grid(row=0, column=0, sticky="w", padx=10, pady=(10, 4))
modified_files_frame = ctk.CTkScrollableFrame(main_right_frame, border_width=1, height=200)
modified_files_frame.grid(row=1, column=0, sticky="nsew", padx=10, pady=(0, 10))

ctk.CTkLabel(main_left_frame, text="1. Select Comic Directory:", font=FONT_HEADER).pack(anchor='w', pady=(0, 4))
entry_directory = ctk.CTkEntry(main_left_frame, width=600, font=FONT_BODY)
entry_directory.pack(fill='x', expand=True, pady=(0, PAD_Y))
ctk.CTkButton(main_left_frame, text="Browse...", command=select_directory_main_tab, width=100).pack(anchor='w', pady=(0, PAD_Y))

ctk.CTkLabel(main_left_frame, text="2. Select Target Image Folder:", font=FONT_HEADER).pack(anchor='w', pady=(0, 4))
entry_image = ctk.CTkEntry(main_left_frame, width=600, font=FONT_BODY)
entry_image.pack(fill='x', expand=True, pady=(0, PAD_Y))
ctk.CTkButton(main_left_frame, text="Browse...", command=select_image_folder, width=100).pack(anchor='w', pady=(0, PAD_Y))

ctk.CTkLabel(main_left_frame, text="3. Select Output Folder (optional):", font=FONT_HEADER).pack(anchor='w', pady=(0, 4))
entry_output = ctk.CTkEntry(main_left_frame, width=600, font=FONT_BODY)
entry_output.pack(fill='x', expand=True, pady=(0, PAD_Y))
ctk.CTkButton(main_left_frame, text="Browse...", command=select_output_folder, width=100).pack(anchor='w', pady=(0, PAD_Y))

options_frame = ctk.CTkFrame(main_left_frame, fg_color="transparent")
options_frame.pack(fill="x", pady=PAD_Y)

ctk.CTkLabel(options_frame, text="Processing Options", font=FONT_HEADER).pack(anchor='w', pady=(0, 8))

first_var, last_var, all_var, last_2_var = ctk.IntVar(), ctk.IntVar(), ctk.IntVar(), ctk.IntVar()
convert_cbr_var = ctk.IntVar(value=1)
ssim_var = ctk.DoubleVar(value=0.9)
cancel_var = ctk.BooleanVar(value=False)
force_renumber_var = ctk.IntVar(value=0)

scan_options_frame = ctk.CTkFrame(options_frame, fg_color="transparent")
scan_options_frame.pack(fill='x')
first_check = ctk.CTkCheckBox(scan_options_frame, text="First Page", variable=first_var, font=FONT_BODY)
first_check.pack(side=tk.LEFT, padx=10)
last_check = ctk.CTkCheckBox(scan_options_frame, text="Last Page", variable=last_var, font=FONT_BODY)
last_check.pack(side=tk.LEFT, padx=10)
last_2_check = ctk.CTkCheckBox(scan_options_frame, text="Last 2 Pages", variable=last_2_var, font=FONT_BODY)
last_2_check.pack(side=tk.LEFT, padx=10)
all_check = ctk.CTkCheckBox(scan_options_frame, text="All Pages", variable=all_var, font=FONT_BODY)
all_check.pack(side=tk.LEFT, padx=10)

cbr_check_frame = ctk.CTkFrame(options_frame, fg_color="transparent")
cbr_check_frame.pack(fill='x', pady=(PAD_Y // 2, 0))
ctk.CTkCheckBox(
    cbr_check_frame,
    text="Automatically convert CBR files to CBZ before processing",
    variable=convert_cbr_var,
    font=FONT_BODY,
).pack(side=tk.LEFT, padx=(10, 0))

force_renumber_check = ctk.CTkCheckBox(
    options_frame,
    text="Force sequential renumbering (re-names all pages even if no image matched)",
    variable=force_renumber_var,
    font=FONT_BODY,
)
force_renumber_check.pack(anchor='w', padx=10, pady=(PAD_Y // 2, 0))

first_var.trace_add("write", on_first_last_checked)
last_var.trace_add("write", on_first_last_checked)
last_2_var.trace_add("write", on_last_2_checked)
all_var.trace_add("write", validate_checkboxes)

button_row = ctk.CTkFrame(main_left_frame, fg_color="transparent")
button_row.pack(pady=(PAD_Y, 0))
ctk.CTkButton(button_row, text="START PAGE REMOVAL", command=start_page_removal_task, font=FONT_BUTTON, height=32, width=200).pack(side=tk.LEFT, padx=(0, 10))
ctk.CTkButton(button_row, text="CANCEL", command=lambda: cancel_var.set(True), font=FONT_BUTTON, height=30, width=150, fg_color="#C62828", hover_color="#b71c1c").pack(side=tk.LEFT)

progress_var = ctk.DoubleVar()
progress_bar = ctk.CTkProgressBar(main_left_frame, variable=progress_var, width=600)
progress_bar.pack(pady=(PAD_Y, 0), fill='x')
progress_bar.set(0)

# --- TAB 2: CBR to CBZ CONVERTER ---
converter_tab.grid_columnconfigure(0, weight=1)

ctk.CTkLabel(converter_tab, text="Select Directory Containing .CBR Files:", font=FONT_HEADER).pack(anchor='w', pady=(0, 4))
entry_directory_converter = ctk.CTkEntry(converter_tab, width=600, font=FONT_BODY)
entry_directory_converter.pack(fill='x', expand=True, pady=(0, PAD_Y))
ctk.CTkButton(converter_tab, text="Browse and Scan for CBR files...", command=select_directory_converter_tab, width=160).pack(anchor='w', pady=(0, PAD_Y))

ctk.CTkLabel(converter_tab, text="Found CBR Files (Ready to Convert)", font=FONT_HEADER).pack(anchor='w', pady=(PAD_Y, 4))
cbr_scroll_frame = ctk.CTkScrollableFrame(converter_tab, border_width=1, height=150)
cbr_scroll_frame.pack(fill=tk.BOTH, expand=True, pady=(0, PAD_Y))

ctk.CTkButton(converter_tab, text="START CONVERSION", command=start_conversion_task, font=FONT_BUTTON, height=40, fg_color="#1565C0", hover_color="#0d47a1").pack(pady=(0, PAD_Y), fill='x')

# --- TAB 3: METADATA EDITOR ---
metadata_tab.grid_columnconfigure(0, weight=1)

ctk.CTkLabel(metadata_tab, text="1. Select Directory Containing .CBZ Files:", font=FONT_HEADER).pack(anchor='w', pady=(0, 4))
entry_directory_metadata = ctk.CTkEntry(metadata_tab, width=600, font=FONT_BODY)
entry_directory_metadata.pack(fill='x', expand=True, pady=(0, PAD_Y))
ctk.CTkButton(metadata_tab, text="Browse and Scan for CBZ files...", command=select_directory_metadata_tab, width=160).pack(anchor='w', pady=(0, PAD_Y))

meta_options_frame = ctk.CTkFrame(metadata_tab, fg_color="transparent")
meta_options_frame.pack(fill="x", pady=PAD_Y)
ctk.CTkLabel(meta_options_frame, text="2. Select Processing Action", font=FONT_HEADER).pack(anchor='w', pady=(0, 8))

metadata_mode_var = ctk.StringVar(value="update")
ctk.CTkRadioButton(meta_options_frame, text="Add / Update Series, Volume, & Number from Filename", variable=metadata_mode_var, value="update", font=FONT_BODY).pack(anchor='w', pady=4)
ctk.CTkRadioButton(meta_options_frame, text="Remove ComicInfo.xml from all files", variable=metadata_mode_var, value="remove", font=FONT_BODY).pack(anchor='w', pady=4)

ctk.CTkLabel(metadata_tab, text="3. Found CBZ Files (Ready to Process)", font=FONT_HEADER).pack(anchor='w', pady=(PAD_Y, 4))
cbz_scroll_frame = ctk.CTkScrollableFrame(metadata_tab, border_width=1, height=150)
cbz_scroll_frame.pack(fill=tk.BOTH, expand=True, pady=(0, PAD_Y))

ctk.CTkButton(metadata_tab, text="START METADATA PROCESSING", command=start_metadata_task, font=FONT_BUTTON, height=40, fg_color="#C62828", hover_color="#b71c1c").pack(pady=(0, PAD_Y), fill='x')

# --- TAB 4: BULK RENAME ---
rename_tab.grid_columnconfigure(0, weight=1)

ctk.CTkLabel(rename_tab, text="1. Select Directory Containing .CBZ Files:", font=FONT_HEADER).pack(anchor='w', pady=(0, 4))
entry_directory_rename = ctk.CTkEntry(rename_tab, width=600, font=FONT_BODY)
entry_directory_rename.pack(fill='x', expand=True, pady=(0, PAD_Y))
ctk.CTkButton(rename_tab, text="Browse...", command=select_directory_rename_tab, width=100).pack(anchor='w', pady=(0, PAD_Y))

rename_options_frame = ctk.CTkFrame(rename_tab, fg_color="transparent")
rename_options_frame.pack(fill="x", pady=PAD_Y)
ctk.CTkLabel(rename_options_frame, text="2. Output Format Options", font=FONT_HEADER).pack(anchor='w', pady=(0, 8))

rename_include_vol_var = ctk.BooleanVar(value=True)
rename_include_hash_var = ctk.BooleanVar(value=True)
rename_zero_pad_var = ctk.BooleanVar(value=True)
rename_include_year_var = ctk.BooleanVar(value=True)

# 2-column grid of checkboxes (saves vertical space)
_rename_opts_grid = ctk.CTkFrame(rename_options_frame, fg_color="transparent")
_rename_opts_grid.pack(fill="x")
_rename_opts_grid.grid_columnconfigure(0, weight=1)
_rename_opts_grid.grid_columnconfigure(1, weight=1)

ctk.CTkCheckBox(_rename_opts_grid, text="Include volume (v<#>)", variable=rename_include_vol_var, font=FONT_BODY).grid(row=0, column=0, sticky="w", padx=10, pady=3)
ctk.CTkCheckBox(_rename_opts_grid, text="Include # before issue (#1006)", variable=rename_include_hash_var, font=FONT_BODY).grid(row=0, column=1, sticky="w", padx=10, pady=3)
ctk.CTkCheckBox(_rename_opts_grid, text="Zero-pad issue to 3 digits (003)", variable=rename_zero_pad_var, font=FONT_BODY).grid(row=1, column=0, sticky="w", padx=10, pady=3)
ctk.CTkCheckBox(_rename_opts_grid, text="Include year ((YYYY))", variable=rename_include_year_var, font=FONT_BODY).grid(row=1, column=1, sticky="w", padx=10, pady=3)

ctk.CTkLabel(rename_tab, text="3. Rename Preview (Old -> New)", font=FONT_HEADER).pack(anchor='w', pady=(PAD_Y, 4))

# Selection count label
_rename_selection_count = ctk.CTkLabel(rename_tab, text="", font=FONT_BODY, text_color="#666666")
_rename_selection_count.pack(anchor='w', padx=10, pady=(0, 2))

# Header row: Select All + Refresh buttons next to the preview label
_header_btn_row = ctk.CTkFrame(rename_tab, fg_color="transparent")
_header_btn_row.pack(anchor='w', padx=10, pady=(0, 4))

_select_all_state = True
def toggle_select_all():
    global _select_all_state
    _select_all_state = not _select_all_state
    for var, _ in _rename_checkbox_vars:
        var.set(_select_all_state)
    _update_selection_count()
    select_all_btn.configure(text="Select None" if _select_all_state else "Select All")

select_all_btn = ctk.CTkButton(
    _header_btn_row,
    text="Select All",
    command=toggle_select_all,
    font=FONT_BODY,
    width=100,
    height=28,
)
select_all_btn.pack(side=tk.LEFT, padx=(0, 5))

def refresh_rename_preview_from_ui():
    directory_path = entry_directory_rename.get()
    if not os.path.isdir(directory_path):
        messagebox.showerror("Error", "Please select a valid comic directory.")
        return
    cancel_var.set(False)
    for widget in rename_scroll_frame.winfo_children():
        widget.destroy()
    _rename_checkbox_vars.clear()
    _rename_states.clear()
    logging.info("--- Refreshing Bulk Rename Preview ---")
    start_threaded_task(
        rename_preview_worker,
        directory_path,
        rename_include_vol_var.get(),
        rename_include_hash_var.get(),
        rename_zero_pad_var.get(),
        rename_include_year_var.get(),
    )

refresh_btn = ctk.CTkButton(
    _header_btn_row,
    text="Refresh",
    command=refresh_rename_preview_from_ui,
    font=FONT_BODY,
    width=90,
    height=28,
)
refresh_btn.pack(side=tk.LEFT)

# Filter dropdown
_filter_var = ctk.StringVar(value="All")
_filter_opts = ctk.CTkOptionMenu(
    _header_btn_row,
    values=["All", "Will Change", "Skipped / Unchanged"],
    variable=_filter_var,
    width=150,
    height=28,
    font=FONT_BODY,
    command=lambda _: _apply_filter(),
)
_filter_opts.pack(side=tk.LEFT, padx=(10, 0))

# Store original checkbox visibility for filtering
_rename_checkbox_widgets = []  # list of (chk_widget, var, entry)

def _update_selection_count():
    checked = sum(1 for var, _ in _rename_checkbox_vars if var.get())
    total = len(_rename_checkbox_vars)
    _rename_selection_count.configure(text=f"{checked} of {total} file(s) selected")

def _apply_filter():
    mode = _filter_var.get()
    for chk, var, entry in _rename_checkbox_widgets:
        skip_reason = entry['skip_reason'] or ''
        would_change = entry['would_change']
        new_name = entry['new_name'] or ''
        from collections import Counter
        # Simple: if we know it's a conflict, we can't easily know here without dup_targets
        # Just use skip_reason and would_change
        if mode == "All":
            chk.pack(anchor="w", padx=4, pady=1)
        elif mode == "Will Change":
            if would_change and not skip_reason:
                chk.pack(anchor="w", padx=4, pady=1)
            else:
                chk.pack_forget()
        elif mode == "Skipped / Unchanged":
            if not would_change or skip_reason:
                chk.pack(anchor="w", padx=4, pady=1)
            else:
                chk.pack_forget()

rename_scroll_frame = ctk.CTkScrollableFrame(rename_tab, border_width=1, height=200)
rename_scroll_frame.pack(fill=tk.BOTH, expand=True, pady=(0, PAD_Y))

# Preview / Apply button row
_rename_button_row = ctk.CTkFrame(rename_tab, fg_color="transparent")
_rename_button_row.pack(pady=(0, PAD_Y), fill='x')

preview_btn = ctk.CTkButton(
    _rename_button_row,
    text="PREVIEW",
    command=start_rename_preview,
    font=FONT_BUTTON,
    height=40,
    fg_color="#7B1FA2",
    hover_color="#6a1b9a",
    width=150,
)
preview_btn.pack(side=tk.LEFT, padx=(0, 5), fill='x', expand=True)

apply_btn = ctk.CTkButton(
    _rename_button_row,
    text="APPLY SELECTED",
    command=start_rename_apply,
    font=FONT_BUTTON,
    height=40,
    fg_color="#C62828",
    hover_color="#b71c1c",
    width=150,
)
apply_btn.pack_forget()  # Hidden until PREVIEW generates entries

# --- List of all action buttons to be managed by the threading logic ---
button_process = None
button_convert = None
button_metadata = None
button_rename = None

for _w in main_left_frame.winfo_children():
    if isinstance(_w, ctk.CTkButton) and _w.cget("text") == "START PAGE REMOVAL":
        button_process = _w
    elif isinstance(_w, ctk.CTkFrame):
        for _btn in _w.winfo_children():
            if isinstance(_btn, ctk.CTkButton) and _btn.cget("text") == "START PAGE REMOVAL":
                button_process = _btn

for _w in converter_tab.winfo_children():
    if isinstance(_w, ctk.CTkButton) and _w.cget("text") == "START CONVERSION":
        button_convert = _w

for _w in metadata_tab.winfo_children():
    if isinstance(_w, ctk.CTkButton) and _w.cget("text") == "START METADATA PROCESSING":
        button_metadata = _w

for _w in rename_tab.winfo_children():
    if isinstance(_w, ctk.CTkButton) and _w.cget("text") == "PREVIEW":
        button_rename = _w
    elif isinstance(_w, ctk.CTkFrame):
        for _btn in _w.winfo_children():
            if isinstance(_btn, ctk.CTkButton) and _btn.cget("text") == "PREVIEW":
                button_rename = _btn

action_buttons = [button_process, button_convert, button_metadata, button_rename]

if __name__ == '__main__':
    # --- Final Setup and Main Loop ---
    validate_checkboxes()
    process_queue()
    root.mainloop()
