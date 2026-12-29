import os
import io
import sys
import shutil
import zipfile
import logging
import logging.handlers
import tkinter as tk
from tkinter import filedialog, messagebox, scrolledtext, ttk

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
                btn.config(state=tk.NORMAL)
        else:
            output_text.configure(state='normal')
            output_text.insert(tk.END, message + '\n')
            output_text.configure(state='disabled')
            output_text.see(tk.END)

    except queue.Empty:
        pass
    finally:
        root.after(100, process_queue)


def start_threaded_task(task_function, *args):
    for btn in action_buttons:
        btn.config(state=tk.DISABLED)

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

def page_removal_logic(directory, target_image_paths, selected_options, convert_cbr_option, cancel_var, ssim_threshold, output_dir=None):
    """The actual processing logic, designed to be run on a worker thread."""
    modified_files = []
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

        if filename.lower().endswith('.cbr'):
            logging.info(f"Found CBR: '{filename}'. Converting...")
            new_cbz_path = converter_logic.convert_single_cbr_to_cbz(file_path)
            if new_cbz_path:
                file_path = new_cbz_path
                already_converted.add(file_path)
                logging.info(f"Converted. Now processing '{os.path.basename(file_path)}'.")
            else:
                logging.error(f"Failed to convert '{filename}'. Skipping.")
                continue

        # Skip CBZs that were just converted from CBR in this same walk (3.1)
        if file_path in already_converted:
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
                modified_files.append(dest_path or file_path)
        else:
            logging.info(f"No matches in {os.path.basename(file_path)}. No changes.")

    logging.info("\n--- Page Removal Complete ---")
    logging.info(f"Successfully modified {len(modified_files)} files.")
    log_queue.put(("showinfo", "Success", f"Processing completed.\nModified {len(modified_files)} files."))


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
    start_threaded_task(page_removal_logic, directory_path, target_images, selected_options, convert_cbr, cancel_var, ssim_var.get(), output_folder)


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
    files_to_convert = listbox_converter_tab.get(0, tk.END)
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
    files_to_process = listbox_metadata_tab.get(0, tk.END)
    if not files_to_process:
        messagebox.showwarning("Warning", "No CBZ files are listed to process.")
        return
    mode = metadata_mode_var.get()
    start_threaded_task(metadata_processing_logic, files_to_process, mode)


# ===================================================================
# BULK RENAME TAB
# ===================================================================

def rename_logic_worker(
    directory: str,
    include_volume: bool,
    include_hash: bool,
    zero_pad_issue: bool,
    include_year: bool,
    cancel_var,
) -> None:
    """The actual rename processing logic, designed to run on a worker thread."""
    logging.info("--- Starting Bulk Rename Process ---")

    # Preview first
    entries = rename_logic.preview_renames(
        directory,
        include_volume=include_volume,
        include_hash=include_hash,
        zero_pad_issue=zero_pad_issue,
        include_year=include_year,
    )

    # Populate the rename preview listbox (thread-safe via root.after)
    def _fill_listbox():
        listbox_rename_tab.delete(0, tk.END)
        for entry in entries:
            old_name = entry['old_name']
            new_name = entry['new_name'] or ''
            skip_reason = entry['skip_reason'] or ''
            if entry['skip_reason']:
                line = "SKIP  %s -> %s  (%s)" % (old_name, new_name, skip_reason)
            elif not entry['would_change']:
                line = "SAME  %s -> %s" % (old_name, new_name)
            else:
                line = "RENAME %s -> %s" % (old_name, new_name)
            listbox_rename_tab.insert(tk.END, line)
        listbox_rename_tab.see(tk.END)

    root.after(0, _fill_listbox)

    total = len(entries)

    # Log preview
    for entry in entries:
        pr = entry['parse_result']
        if entry['skip_reason']:
            logging.info(f"SKIP  {entry['old_name']}: {entry['skip_reason']}")
        elif not entry['would_change']:
            logging.info(f"SAME  {entry['old_name']}")
        else:
            logging.info(f"RENAME {entry['old_name']} -> {entry['new_name']}")

    # Apply renames
    def cancel_check():
        return cancel_var.get()

    renamed, skipped, messages = rename_logic.apply_renames(entries, cancel_check=cancel_check)

    for msg in messages:
        logging.info(msg)

    logging.info(f"\n--- Bulk Rename Complete ---")
    logging.info(f"Renamed: {renamed}, Skipped: {skipped}, Total: {total}")
    log_queue.put(("showinfo", "Bulk Rename Complete",
                   f"Renamed {renamed} file(s).\nSkipped {skipped} file(s).\nTotal {total} file(s)."))


def start_rename_task() -> None:
    """This function runs on the main thread. It gathers GUI inputs and starts the worker thread."""
    directory_path = entry_directory_rename.get()
    if not os.path.isdir(directory_path):
        messagebox.showerror("Error", "Please select a valid comic directory.")
        return

    cancel_var.set(False)
    logging.info("--- Starting Bulk Rename Process ---")
    start_threaded_task(
        rename_logic_worker,
        directory_path,
        rename_include_vol_var.get(),
        rename_include_hash_var.get(),
        rename_zero_pad_var.get(),
        rename_include_year_var.get(),
        cancel_var,
    )


# ===================================================================
# GUI HELPER FUNCTIONS
# ===================================================================

def select_directory_main_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory.delete(0, tk.END)
        entry_directory.insert(0, directory)


def select_image_folder():
    directory = filedialog.askdirectory()
    if directory:
        entry_image.delete(0, tk.END)
        entry_image.insert(0, directory)


def select_output_folder():
    directory = filedialog.askdirectory()
    if directory:
        entry_output.delete(0, tk.END)
        entry_output.insert(0, directory)


def validate_checkboxes(*args):
    if all_var.get():
        first_check.config(state=tk.DISABLED)
        first_var.set(0)
        last_check.config(state=tk.DISABLED)
        last_var.set(0)
        last_2_check.config(state=tk.DISABLED)
        last_2_var.set(0)
    else:
        first_check.config(state=tk.NORMAL)
        last_check.config(state=tk.NORMAL)
        last_2_check.config(state=tk.NORMAL)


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
        entry_directory_converter.delete(0, tk.END)
        entry_directory_converter.insert(0, directory)
        populate_cbr_list(directory)


def populate_cbr_list(directory):
    listbox_converter_tab.delete(0, tk.END)
    logging.info(f"[Converter] Scanning '{directory}' for .cbr files...")
    cbr_files_found = []
    for dirpath, _, filenames in os.walk(directory):
        for filename in filenames:
            if filename.lower().endswith('.cbr'):
                cbr_files_found.append(os.path.join(dirpath, filename))

    if cbr_files_found:
        for file_path in sorted(cbr_files_found):
            listbox_converter_tab.insert(tk.END, file_path)
        logging.info(f"[Converter] Found {len(cbr_files_found)} .cbr file(s). Ready to convert.")
    else:
        logging.info("[Converter] No .cbr files found in the selected directory.")


def select_directory_metadata_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory_metadata.delete(0, tk.END)
        entry_directory_metadata.insert(0, directory)
        listbox_metadata_tab.delete(0, tk.END)
        logging.info(f"[Metadata] Scanning '{directory}' for .cbz files...")
        cbz_files = [os.path.join(directory, f) for f in os.listdir(directory) if f.lower().endswith('.cbz')]
        if cbz_files:
            for f in sorted(cbz_files):
                listbox_metadata_tab.insert(tk.END, f)
            logging.info(f"[Metadata] Found {len(cbz_files)} file(s).")
        else:
            logging.info("[Metadata] No .cbz files found.")


def select_directory_rename_tab():
    directory = filedialog.askdirectory()
    if directory:
        entry_directory_rename.delete(0, tk.END)
        entry_directory_rename.insert(0, directory)


# ===================================================================
# GUI SETUP
# ===================================================================

root = tk.Tk()
root.title("Comic Processing Tool v4.0 (Threaded)")
root.geometry("850x700")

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

# --- Create Tab Control and Tabs ---
tab_control = ttk.Notebook(root)
page_remover_tab = ttk.Frame(tab_control, padding=10)
converter_tab = ttk.Frame(tab_control, padding=10)
metadata_tab = ttk.Frame(tab_control, padding=10)
rename_tab = ttk.Frame(tab_control, padding=10)
tab_control.add(page_remover_tab, text='Page Remover')
tab_control.add(converter_tab, text='CBR to CBZ Converter')
tab_control.add(metadata_tab, text='Metadata Editor')
tab_control.add(rename_tab, text='Bulk Rename')
tab_control.pack(expand=1, fill="both")

# --- Global Log Output Frame ---
log_frame = tk.LabelFrame(root, text="Log Output", font=("Helvetica", 10, "bold"), padx=10, pady=10)
log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=(0, 10))
output_text = scrolledtext.ScrolledText(log_frame, wrap=tk.WORD, height=15, state='disabled', bg='black', fg='lightgrey')
output_text.pack(fill=tk.BOTH, expand=True)

# ===================================================================
# BUILD EACH TAB'S WIDGETS
# ===================================================================

# --- TAB 1: PAGE REMOVER ---
main_left_frame = tk.Frame(page_remover_tab)
main_left_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True, padx=(0, 5))
main_right_frame = tk.LabelFrame(page_remover_tab, text="Modified Files", font=("Helvetica", 10, "bold"), padx=10, pady=10)
main_right_frame.pack(side=tk.RIGHT, fill=tk.BOTH, expand=True, padx=(5, 0))

tk.Label(main_left_frame, text="1. Select Comic Directory:", font=("Helvetica", 10, "bold")).pack(anchor='w')
entry_directory = tk.Entry(main_left_frame, width=70)
entry_directory.pack(fill='x', expand=True)
tk.Button(main_left_frame, text="Browse...", command=select_directory_main_tab).pack(anchor='w', pady=(0, 10))

tk.Label(main_left_frame, text="2. Select Target Image Folder:", font=("Helvetica", 10, "bold")).pack(anchor='w')
entry_image = tk.Entry(main_left_frame, width=70)
entry_image.pack(fill='x', expand=True)
tk.Button(main_left_frame, text="Browse...", command=select_image_folder).pack(anchor='w', pady=(0, 10))

tk.Label(main_left_frame, text="3. Select Output Folder (optional):", font=("Helvetica", 10, "bold")).pack(anchor='w')
entry_output = tk.Entry(main_left_frame, width=70)
entry_output.pack(fill='x', expand=True)
tk.Button(main_left_frame, text="Browse...", command=select_output_folder).pack(anchor='w', pady=(0, 10))

options_frame = tk.LabelFrame(main_left_frame, text="3. Processing Options", font=("Helvetica", 10, "bold"), padx=10, pady=10)
options_frame.pack(fill="x", pady=10)

first_var, last_var, all_var, last_2_var = tk.IntVar(), tk.IntVar(), tk.IntVar(), tk.IntVar()
convert_cbr_var = tk.IntVar(value=1)
ssim_var = tk.DoubleVar(value=0.7)
cancel_var = tk.BooleanVar(value=False)

scan_options_frame = tk.Frame(options_frame)
scan_options_frame.pack(fill='x')
first_check = tk.Checkbutton(scan_options_frame, text="First Page", variable=first_var)
first_check.pack(side=tk.LEFT, padx=5)
last_check = tk.Checkbutton(scan_options_frame, text="Last Page", variable=last_var)
last_check.pack(side=tk.LEFT, padx=5)
last_2_check = tk.Checkbutton(scan_options_frame, text="Last 2 Pages", variable=last_2_var)
last_2_check.pack(side=tk.LEFT, padx=5)
all_check = tk.Checkbutton(scan_options_frame, text="All Pages", variable=all_var)
all_check.pack(side=tk.LEFT, padx=5)

cbr_check_frame = tk.Frame(options_frame)
cbr_check_frame.pack(fill='x', pady=(10, 0))
tk.Checkbutton(cbr_check_frame, text="Automatically convert CBR files to CBZ before processing", variable=convert_cbr_var).pack(side=tk.LEFT)

ssim_frame = tk.Frame(options_frame)
ssim_frame.pack(fill='x', pady=(10, 0))
tk.Label(ssim_frame, text="SSIM match threshold:").pack(side=tk.LEFT, padx=(0, 5))
tk.Spinbox(ssim_frame, from_=0.1, to=0.99, increment=0.05, textvariable=ssim_var, width=6).pack(side=tk.LEFT)
tk.Label(ssim_frame, text="(higher = stricter match)").pack(side=tk.LEFT, padx=(5, 0))

first_var.trace_add("write", on_first_last_checked)
last_var.trace_add("write", on_first_last_checked)
last_2_var.trace_add("write", on_last_2_checked)
all_var.trace_add("write", validate_checkboxes)

button_process = tk.Button(main_left_frame, text="START PAGE REMOVAL", font=("Helvetica", 12, "bold"), bg="#4CAF50", fg="white", command=start_page_removal_task)
button_process.pack(pady=20, fill='x', ipady=5)

button_cancel = tk.Button(main_left_frame, text="CANCEL", font=("Helvetica", 10, "bold"), bg="#f44336", fg="white", command=lambda: cancel_var.set(True))
button_cancel.pack(pady=(0, 10), fill='x', ipady=3)

progress_var = tk.DoubleVar()
progress_bar = ttk.Progressbar(main_left_frame, variable=progress_var, maximum=100, length=300)
progress_bar.pack(pady=(0, 20), fill='x')

listbox_scrollbar = tk.Scrollbar(main_right_frame, orient="vertical")
listbox_main_tab = tk.Listbox(main_right_frame, yscrollcommand=listbox_scrollbar.set)
listbox_scrollbar.config(command=listbox_main_tab.yview)
listbox_scrollbar.pack(side=tk.RIGHT, fill=tk.Y)
listbox_main_tab.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

# --- TAB 2: CBR to CBZ CONVERTER ---
tk.Label(converter_tab, text="Select Directory Containing .CBR Files:", font=("Helvetica", 10, "bold")).pack(anchor='w')
entry_directory_converter = tk.Entry(converter_tab, width=70)
entry_directory_converter.pack(fill='x', expand=True, pady=(0, 5))
tk.Button(converter_tab, text="Browse and Scan for CBR files...", command=select_directory_converter_tab).pack(anchor='w', pady=(0, 10))

list_frame_converter = tk.LabelFrame(converter_tab, text="Found CBR Files (Ready to Convert)", font=("Helvetica", 10, "bold"), padx=10, pady=10)
list_frame_converter.pack(fill=tk.BOTH, expand=True)
listbox_scrollbar_converter = tk.Scrollbar(list_frame_converter, orient="vertical")
listbox_converter_tab = tk.Listbox(list_frame_converter, yscrollcommand=listbox_scrollbar_converter.set)
listbox_scrollbar_converter.config(command=listbox_converter_tab.yview)
listbox_scrollbar_converter.pack(side=tk.RIGHT, fill=tk.Y)
listbox_converter_tab.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

button_convert = tk.Button(converter_tab, text="START CONVERSION", font=("Helvetica", 12, "bold"), bg="#008CBA", fg="white", command=start_conversion_task)
button_convert.pack(pady=20, fill='x', ipady=5)

# --- TAB 3: METADATA EDITOR ---
tk.Label(metadata_tab, text="1. Select Directory Containing .CBZ Files:", font=("Helvetica", 10, "bold")).pack(anchor='w')
entry_directory_metadata = tk.Entry(metadata_tab, width=70)
entry_directory_metadata.pack(fill='x', expand=True, pady=(0, 5))
tk.Button(metadata_tab, text="Browse and Scan for CBZ files...", command=select_directory_metadata_tab).pack(anchor='w', pady=(0, 10))

meta_options_frame = tk.LabelFrame(metadata_tab, text="2. Select Processing Action", font=("Helvetica", 10, "bold"), padx=10, pady=10)
meta_options_frame.pack(fill="x", pady=10)

metadata_mode_var = tk.StringVar(value="update")
tk.Radiobutton(meta_options_frame, text="Add / Update Series, Volume, & Number from Filename", variable=metadata_mode_var, value="update").pack(anchor='w')
tk.Radiobutton(meta_options_frame, text="Remove ComicInfo.xml from all files", variable=metadata_mode_var, value="remove").pack(anchor='w')

list_frame_metadata = tk.LabelFrame(metadata_tab, text="3. Found CBZ Files (Ready to Process)", font=("Helvetica", 10, "bold"), padx=10, pady=10)
list_frame_metadata.pack(fill=tk.BOTH, expand=True)
listbox_scrollbar_metadata = tk.Scrollbar(list_frame_metadata, orient="vertical")
listbox_metadata_tab = tk.Listbox(list_frame_metadata, yscrollcommand=listbox_scrollbar_metadata.set)
listbox_scrollbar_metadata.config(command=listbox_metadata_tab.yview)
listbox_scrollbar_metadata.pack(side=tk.RIGHT, fill=tk.Y)
listbox_metadata_tab.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

button_metadata = tk.Button(metadata_tab, text="START METADATA PROCESSING", font=("Helvetica", 12, "bold"), bg="#f44336", fg="white", command=start_metadata_task)
button_metadata.pack(pady=20, fill='x', ipady=5)

# --- TAB 4: BULK RENAME ---
tk.Label(rename_tab, text="1. Select Directory Containing .CBZ Files:", font=("Helvetica", 10, "bold")).pack(anchor='w')
entry_directory_rename = tk.Entry(rename_tab, width=70)
entry_directory_rename.pack(fill='x', expand=True, pady=(0, 5))
tk.Button(rename_tab, text="Browse...", command=select_directory_rename_tab).pack(anchor='w', pady=(0, 10))

rename_options_frame = tk.LabelFrame(rename_tab, text="2. Output Format Options", font=("Helvetica", 10, "bold"), padx=10, pady=10)
rename_options_frame.pack(fill="x", pady=10)

rename_include_vol_var = tk.BooleanVar(value=True)
rename_include_hash_var = tk.BooleanVar(value=True)
rename_zero_pad_var = tk.BooleanVar(value=True)
rename_include_year_var = tk.BooleanVar(value=True)

tk.Checkbutton(rename_options_frame, text="Include volume (v<#>)", variable=rename_include_vol_var).pack(anchor='w')
tk.Checkbutton(rename_options_frame, text="Include # before issue (#1006)", variable=rename_include_hash_var).pack(anchor='w')
tk.Checkbutton(rename_options_frame, text="Zero-pad issue to 3 digits (003)", variable=rename_zero_pad_var).pack(anchor='w')
tk.Checkbutton(rename_options_frame, text="Include year ((YYYY))", variable=rename_include_year_var).pack(anchor='w')

rename_list_frame = tk.LabelFrame(rename_tab, text="3. Rename Preview (Old -> New)", font=("Helvetica", 10, "bold"), padx=10, pady=10)
rename_list_frame.pack(fill=tk.BOTH, expand=True, pady=(10, 0))

listbox_scrollbar_rename = tk.Scrollbar(rename_list_frame, orient="vertical")
listbox_rename_tab = tk.Listbox(rename_list_frame, yscrollcommand=listbox_scrollbar_rename.set, height=12, font=("Consolas", 10))
listbox_scrollbar_rename.config(command=listbox_rename_tab.yview)
listbox_scrollbar_rename.pack(side=tk.RIGHT, fill=tk.Y)
listbox_rename_tab.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)

button_rename = tk.Button(rename_tab, text="START BULK RENAME", font=("Helvetica", 12, "bold"), bg="#9C27B0", fg="white", command=start_rename_task)
button_rename.pack(pady=20, fill='x', ipady=5)

# --- List of all action buttons to be managed by the threading logic ---
action_buttons = [button_process, button_convert, button_metadata, button_rename]

if __name__ == '__main__':
    # --- Final Setup and Main Loop ---
    validate_checkboxes()
    process_queue()
    root.mainloop()
