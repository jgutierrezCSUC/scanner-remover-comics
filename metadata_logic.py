import os
import threading
import re
import shutil
import zipfile
import logging
import atexit
import archive_utils
import io
import xml.etree.ElementTree as ET

def _strip_namespace_from_xml(xml_content):
    """
    Parses XML content and removes all namespace prefixes and URIs.
    This simplifies parsing for XML files from various sources.
    """
    it = ET.iterparse(io.BytesIO(xml_content))
    for _, el in it:
        if '}' in el.tag:
            el.tag = el.tag.split('}', 1)[1]
        for name in list(el.attrib):
            if '}' in name:
                new_name = name.split('}', 1)[1]
                el.attrib[new_name] = el.attrib.pop(name)
    return it.root

def parse_comic_filename(filename):
    """
    Parses a .cbz filename to get series, issue, and volume.
    Tries multiple specific patterns first before falling back to general ones.
    """
    # Pattern 1: Handles "SP" year annuals
    match = re.match(r'^(.*?)\s+v(\d+)\s+SP(\d{4})(?:\s+\(\d{4}\))?\s*\.cbz$', filename, re.IGNORECASE)
    if match:
        series = match.group(1).strip()
        volume = match.group(2)
        issue_number = f"Annual {match.group(3)}"
        return series, issue_number, volume

    # Pattern 2: Handles standard, decimal, and dot-letter issues
    match = re.match(r'^(.*?)\s+v(\d+)\s+(.*?)\s*(\d+(\.\w+)?)(?:\s+\(\d{4}\))?\s*\.cbz$', filename, re.IGNORECASE)
    if match:
        series = f"{match.group(1).strip()} {match.group(3).strip()}".strip()
        volume = match.group(2)
        issue_number = match.group(4)
        return series, issue_number, volume

    # Pattern 3: Handle series with parenthetical info (e.g., Blade 01 (2023 Series).cbz)
    # Exclude "(of N)" because that's handled by Pattern 4.
    match = re.match(r'^(.*?)\s+(\d+(\.\w+)?)\s+\((?!\s*of\s+\d+)(.*?)\)\s*\.cbz$', filename, re.IGNORECASE)
    if match:
        series = f"{match.group(1).strip()} ({match.group(4).strip()})".strip()
        issue_number = match.group(2)
        return series, issue_number, "1" # Assume Volume 1

    # Pattern 4: Fallback for files with no volume tag
    match = re.match(r'^(.*?)\s+(\d+(\.\w+)?)(?:\s+\(of\s+\d+\))?(?:\s+\(\d{4}\))?\s*\.cbz$', filename, re.IGNORECASE)
    if match:
        series = match.group(1).strip()
        issue_number = match.group(2)
        return series, issue_number, "1" # Assume Volume 1

    return None, None, None

def _update_or_create_tag(root, tag_name, value):
    """Helper function to find a tag and update its text, or create it if it doesn't exist."""
    elem = root.find(tag_name)
    if elem is None:
        elem = ET.SubElement(root, tag_name)
    elem.text = str(value)



# --- Temp file/directory registry for crash-safe cleanup ---
_temp_cleanup_paths = set()
_temp_cleanup_lock = threading.Lock() if "threading" in globals() else None

def _register_temp(path, is_dir=False):
    with (_temp_cleanup_lock if _temp_cleanup_lock else __import__("threading").Lock()):
        _temp_cleanup_paths.add((os.path.abspath(path), is_dir))

def _cleanup_registered_temps():
    with (_temp_cleanup_lock if _temp_cleanup_lock else __import__("threading").Lock()):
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

def process_comic_metadata(cbz_path, mode):
    """
    Efficiently processes a CBZ file to add/update or remove ComicInfo.xml.
    """
    filename = os.path.basename(cbz_path)

    # Pre-compute XML for update mode (needs filename parsing before rebuild)
    updated_xml_bytes = None
    xml_found_in_source = False
    xml_in_source = False

    if mode == 'update':
        series, issue_number, volume = parse_comic_filename(filename)
        if not all([series, issue_number, volume]):
            logging.warning(f"Skipping {filename}: filename format not recognized.")
            return 'SKIPPED_UNPARSEABLE', "Filename format not recognized or is set to be ignored."

        with zipfile.ZipFile(cbz_path, 'r') as source_zip:
            # Case-insensitive lookup for ComicInfo.xml (matches archive_utils behavior)
            comic_info_name = next(
                (n for n in source_zip.namelist() if n.lower() == 'comicinfo.xml'),
                None
            )
            if comic_info_name is not None:
                try:
                    xml_content = source_zip.read(comic_info_name)
                    root = _strip_namespace_from_xml(xml_content)
                    xml_found_in_source = True
                except ET.ParseError:
                    logging.warning(f"Malformed ComicInfo.xml in {filename}; starting fresh.")
                    root = ET.Element('ComicInfo')
                    xml_found_in_source = True
            else:
                root = ET.Element('ComicInfo')
                xml_found_in_source = False

        # --- Number tag logic ---
        number_for_tag = issue_number
        if '.' in issue_number:
            parts = issue_number.split('.', 1)
            if len(parts) > 1 and parts[1].isalpha():
                number_for_tag = f"{parts[0]}.1"

        number_for_title = issue_number

        if issue_number.lower().startswith('annual'):
            number_for_tag = issue_number
            number_for_title = issue_number
            formatted_title = f"{series} v{volume} {number_for_title}"
        else:
            number_for_title = number_for_title.lstrip('0')
            if number_for_title.startswith('.'):
                number_for_title = '0' + number_for_title
            if not number_for_title and len(issue_number) > 0:
                number_for_title = '0'
            formatted_title = f"{series} v{volume} #{number_for_title}"

        number_for_tag = number_for_tag.lstrip('0')
        if number_for_tag.startswith('.'):
            number_for_tag = '0' + number_for_tag
        if not number_for_tag and len(issue_number) > 0:
            number_for_tag = '0'

        # Respect existing ComicInfo.xml tags (metadata beats file name);
        # only fill in tags that are missing from the source XML.
        if root.find('Series') is None:
            _update_or_create_tag(root, 'Series', series)
        if root.find('Volume') is None:
            _update_or_create_tag(root, 'Volume', volume)
        if root.find('Number') is None:
            _update_or_create_tag(root, 'Number', number_for_tag)
        if root.find('Title') is None:
            _update_or_create_tag(root, 'Title', formatted_title)

        updated_xml_bytes = ET.tostring(root, encoding='utf-8', xml_declaration=True)

    elif mode == 'remove':
        with zipfile.ZipFile(cbz_path, 'r') as source_zip:
            xml_in_source = any(f.lower() == 'comicinfo.xml' for f in source_zip.namelist())

    def process_entries(source_zip, target_zip):
        # Copy all non-ComicInfo entries
        for item in source_zip.infolist():
            if item.filename.lower() == 'comicinfo.xml':
                continue
            target_zip.writestr(item, source_zip.read(item.filename))

    def comic_info_update_cb(comic_info_bytes):
        # For update mode, return the pre-built XML. For remove mode, never called.
        return updated_xml_bytes

    success, _message = archive_utils.rebuild_archive(
        cbz_path, cbz_path, process_entries,
        comic_info_update_callback=(comic_info_update_cb if mode == 'update' else None)
    )

    if not success:
        return 'FAILURE_EXCEPTION', "Archive rebuild failed."

    if mode == 'update':
        message = "Updated existing ComicInfo.xml." if xml_found_in_source else "Created new ComicInfo.xml."
        status = 'SUCCESS_UPDATED' if xml_found_in_source else 'SUCCESS_CREATED'
    elif mode == 'remove':
        if xml_in_source:
            status = 'SUCCESS_REMOVED'
            message = "ComicInfo.xml was removed."
        else:
            status = 'SKIPPED_NO_XML'
            message = "No ComicInfo.xml found to remove."
    else:
        status = 'FAILURE_UNKNOWN'
        message = "Unknown mode."

    return status, message

