import os
import shutil
import zipfile
import logging
import threading
import atexit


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


def rebuild_archive(source_path, dest_path, process_entries_callback, comic_info_update_callback=None):
    """
    Rebuild a CBZ/CBZ-like archive with backup-before-modify, temp-file validation,
    and restore-on-failure safety.

    Args:
        source_path:   Path to the source archive (read-only).
        dest_path:     Path where the rebuilt archive will be written.
                       May equal source_path (in-place overwrite).
        process_entries_callback(source_zip, target_zip):
                       Callback invoked with both ZipFile handles open.
                       Should copy/transform entries from source to target.
        comic_info_update_callback(comic_info_bytes):
                       Optional callback to transform ComicInfo.xml bytes.
                       If provided and ComicInfo.xml exists in source, its bytes
                       are passed through this callback and written as
                       'ComicInfo.xml' in the target.

    Returns:
        (True, message) on success, (False, message) on failure.
    """
    temp_path = dest_path + '.tmp'
    backup_path = dest_path + '.bak'
    _register_temp(temp_path)
    _register_temp(backup_path)
    backup_created = False

    try:
        # Create a backup before any destructive rewrite
        if os.path.exists(dest_path):
            shutil.copy2(dest_path, backup_path)
            backup_created = True

        with zipfile.ZipFile(source_path, 'r') as source_zip, \
             zipfile.ZipFile(temp_path, 'w', zipfile.ZIP_DEFLATED) as target_zip:

            # Handle ComicInfo.xml update if callback provided
            comic_info_name = next(
                (n for n in source_zip.namelist() if n.lower() == 'comicinfo.xml'),
                None
            )
            if comic_info_update_callback is not None:
                comic_info_content = source_zip.read(comic_info_name) if comic_info_name is not None else None
                updated_content = comic_info_update_callback(comic_info_content)
                target_zip.writestr('ComicInfo.xml', updated_content)

            # Let the caller process remaining entries
            process_entries_callback(source_zip, target_zip)

        # Validate the new archive is readable before replacing
        with zipfile.ZipFile(temp_path, 'r') as test_zip:
            bad = test_zip.testzip()
            if bad is not None:
                raise zipfile.BadZipFile(f"New archive contains corrupt entry: {bad}")

        # Replace destination with validated temp archive
        os.replace(temp_path, dest_path)

        # Success: remove the backup
        if backup_created and os.path.exists(backup_path):
            os.remove(backup_path)

        return True, "Success"

    except BaseException as e:
        logging.error(f"Failed to rebuild {os.path.basename(dest_path)}: {e}", exc_info=True)
        if os.path.exists(temp_path):
            try:
                os.remove(temp_path)
            except OSError:
                pass

        # Restore from backup if the destination is missing or unreadable
        need_restore = (not os.path.exists(dest_path))
        if not need_restore and backup_created and os.path.exists(backup_path):
            try:
                with zipfile.ZipFile(dest_path, 'r') as z:
                    z.testzip()
            except Exception:
                need_restore = True
        if need_restore and backup_created and os.path.exists(backup_path):
            shutil.move(backup_path, dest_path)
            logging.warning(f"Restored {os.path.basename(dest_path)} from backup after failure.")
        elif backup_created and os.path.exists(backup_path):
            os.remove(backup_path)
        return False, str(e)