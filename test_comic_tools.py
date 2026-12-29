import os
import io
import zipfile
import tempfile
import unittest
import xml.etree.ElementTree as ET

import metadata_logic
import main_program


def make_cbz(path, image_files, comic_info_xml=None):
    """Create a test CBZ at `path` with given image files and optional ComicInfo.xml."""
    with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in image_files.items():
            zf.writestr(name, data)
        if comic_info_xml is not None:
            zf.writestr('ComicInfo.xml', comic_info_xml)


class TestParseComicFilename(unittest.TestCase):
    def test_sp_annual(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Batman v5 SP2015.cbz")
        self.assertEqual((series, issue, volume), ("Batman", "Annual 2015", "5"))

    def test_sp_annual_with_year_parens(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Batman v5 SP2015 (2015).cbz")
        self.assertEqual((series, issue, volume), ("Batman", "Annual 2015", "5"))

    def test_standard_issue(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Batman v1 001.cbz")
        self.assertEqual((series, issue, volume), ("Batman", "001", "1"))

    def test_standard_issue_with_year(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Batman v1 001 (2020).cbz")
        self.assertEqual((series, issue, volume), ("Batman", "001", "1"))

    def test_decimal_issue(self):
        series, issue, volume = metadata_logic.parse_comic_filename("X-Men v2 023.1.cbz")
        self.assertEqual((series, issue, volume), ("X-Men", "023.1", "2"))

    def test_dot_letter_issue(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Spider-Man v3 054.LR.cbz")
        self.assertEqual((series, issue, volume), ("Spider-Man", "054.LR", "3"))

    def test_fallback_no_volume(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Series 001.cbz")
        self.assertEqual((series, issue, volume), ("Series", "001", "1"))

    def test_fallback_with_of(self):
        series, issue, volume = metadata_logic.parse_comic_filename("Series 001 (of 5).cbz")
        self.assertEqual((series, issue, volume), ("Series", "001", "1"))

    def test_unparseable(self):
        series, issue, volume = metadata_logic.parse_comic_filename("random_file.cbz")
        self.assertEqual((series, issue, volume), (None, None, None))


class TestUpdateComicInfo(unittest.TestCase):
    def test_page_count_decrement(self):
        xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo><PageCount>22</PageCount></ComicInfo>'
        result = main_program.update_comic_info(xml, pages_removed_count=2, original_page_count=22)
        root = ET.fromstring(result)
        self.assertEqual(root.find('.//PageCount').text, '20')

    def test_creates_page_count_when_missing(self):
        xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo><Title>Test</Title></ComicInfo>'
        result = main_program.update_comic_info(xml, pages_removed_count=1, original_page_count=10)
        root = ET.fromstring(result)
        self.assertEqual(root.find('.//PageCount').text, '9')

    def test_strips_namespace(self):
        xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo xmlns="http://www.example.com"><PageCount>10</PageCount></ComicInfo>'
        result = main_program.update_comic_info(xml, pages_removed_count=3, original_page_count=10)
        root = ET.fromstring(result)
        self.assertEqual(root.find('.//PageCount').text, '7')

    def test_malformed_xml_starts_fresh(self):
        xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo><PageCount>unclosed'
        result = main_program.update_comic_info(xml, pages_removed_count=1, original_page_count=10)
        root = ET.fromstring(result)
        # Malformed input is replaced by a fresh ComicInfo; PageCount still set from args
        self.assertEqual(root.find('.//PageCount').text, '9')


class TestProcessComicMetadata(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.cbz_path = os.path.join(self.tmpdir, 'test.cbz')

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_cbz(self, comic_info_xml=None, comic_info_name='ComicInfo.xml', images=None, filename='Batman v1 001.cbz'):
        if images is None:
            images = {'001.jpg': b'dummy-image-data'}
        cbz_path = os.path.join(self.tmpdir, filename)
        with zipfile.ZipFile(cbz_path, 'w', zipfile.ZIP_DEFLATED) as zf:
            for name, data in images.items():
                zf.writestr(name, data)
            if comic_info_xml is not None:
                zf.writestr(comic_info_name, comic_info_xml)
        self.cbz_path = cbz_path
        return self.cbz_path

    def test_case_insensitive_lookup_updates_existing_xml(self):
        # lowercase comicinfo.xml should still be found and updated
        xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo><Series>Old</Series></ComicInfo>'
        self._make_cbz(comic_info_xml=xml, comic_info_name='comicinfo.xml')
        status, message = metadata_logic.process_comic_metadata(self.cbz_path, 'update')
        self.assertTrue(status.startswith('SUCCESS'))
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            root = ET.fromstring(z.read('ComicInfo.xml'))
            # Existing Series preserved (metadata beats file name)
            self.assertEqual(root.find('Series').text, 'Old')
            # Missing tags filled from filename
            self.assertEqual(root.find('Volume').text, '1')
            self.assertIsNotNone(root.find('Number'))
            self.assertIsNotNone(root.find('Title'))

    def test_malformed_xml_recovers_fresh(self):
        bad_xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo><PageCount>unclosed'
        self._make_cbz(comic_info_xml=bad_xml)
        status, message = metadata_logic.process_comic_metadata(self.cbz_path, 'update')
        self.assertTrue(status.startswith('SUCCESS'))
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            root = ET.fromstring(z.read('ComicInfo.xml'))
            self.assertEqual(root.find('Series').text, 'Batman')

    def test_unparseable_filename_skips_not_fails(self):
        self._make_cbz(filename='random_file.cbz')
        status, message = metadata_logic.process_comic_metadata(self.cbz_path, 'update')
        self.assertEqual(status, 'SKIPPED_UNPARSEABLE')

    def test_existing_metadata_not_overwritten(self):
        xml = b'<?xml version="1.0" encoding="utf-8"?><ComicInfo><Series>Existing Series</Series><Volume>5</Volume></ComicInfo>'
        self._make_cbz(comic_info_xml=xml)
        status, message = metadata_logic.process_comic_metadata(self.cbz_path, 'update')
        self.assertTrue(status.startswith('SUCCESS'))
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            root = ET.fromstring(z.read('ComicInfo.xml'))
            # Existing Series and Volume preserved; Number/Title filled from filename
            self.assertEqual(root.find('Series').text, 'Existing Series')
            self.assertEqual(root.find('Volume').text, '5')
            self.assertIsNotNone(root.find('Number'))
            self.assertIsNotNone(root.find('Title'))

    def test_add_comic_info_when_none_exists(self):
        # CBZ with no ComicInfo.xml should get one created from filename
        self._make_cbz(comic_info_xml=None)
        status, message = metadata_logic.process_comic_metadata(self.cbz_path, 'update')
        self.assertTrue(status.startswith('SUCCESS'))
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            names = [n.lower() for n in z.namelist()]
            self.assertIn('comicinfo.xml', names)
            root = ET.fromstring(z.read('ComicInfo.xml'))
            self.assertEqual(root.find('Series').text, 'Batman')
            self.assertEqual(root.find('Volume').text, '1')
            self.assertIsNotNone(root.find('Number'))
            self.assertIsNotNone(root.find('Title'))


class TestRebuildCbzArchive(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.mkdtemp()
        self.cbz_path = os.path.join(self.tmpdir, 'test.cbz')

    def tearDown(self):
        import shutil
        shutil.rmtree(self.tmpdir, ignore_errors=True)

    def _make_cbz(self, page_count=5):
        images = {f"{i:03d}.jpg": b'dummy-image-data' for i in range(1, page_count + 1)}
        xml = f'<?xml version="1.0" encoding="utf-8"?><ComicInfo><PageCount>{page_count}</PageCount></ComicInfo>'.encode('utf-8')
        make_cbz(self.cbz_path, images, xml)
        return self.cbz_path

    def test_removes_pages_and_updates_count(self):
        self._make_cbz(page_count=5)
        success = main_program.rebuild_cbz_archive(self.cbz_path, ["003.jpg", "005.jpg"], original_page_count=5)
        self.assertTrue(success)
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            self.assertIsNone(z.testzip())
            names = sorted(n for n in z.namelist() if n.lower().endswith('.jpg'))
            self.assertEqual(names, ['001.jpg', '002.jpg', '003.jpg'])
            root = ET.fromstring(z.read('ComicInfo.xml'))
            self.assertEqual(root.find('.//PageCount').text, '3')

    def test_skip_renumber_when_already_sequential(self):
        self._make_cbz(page_count=5)
        success = main_program.rebuild_cbz_archive(self.cbz_path, ["005.jpg"], original_page_count=5)
        self.assertTrue(success)
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            names = sorted(n for n in z.namelist() if n.lower().endswith('.jpg'))
            self.assertEqual(names, ['001.jpg', '002.jpg', '003.jpg', '004.jpg'])
            root = ET.fromstring(z.read('ComicInfo.xml'))
            self.assertEqual(root.find('.//PageCount').text, '4')

    def test_no_comic_info_no_crash(self):
        images = {f"{i:03d}.jpg": b'dummy-image-data' for i in range(1, 4)}
        make_cbz(self.cbz_path, images, comic_info_xml=None)
        success = main_program.rebuild_cbz_archive(self.cbz_path, [], original_page_count=3)
        self.assertTrue(success)
        with zipfile.ZipFile(self.cbz_path, 'r') as z:
            self.assertIsNone(z.testzip())

    def test_output_to_new_folder(self):
        out_dir = os.path.join(self.tmpdir, 'output')
        os.makedirs(out_dir)
        dest_path = os.path.join(out_dir, 'test.cbz')

        self._make_cbz(page_count=5)
        success = main_program.rebuild_cbz_archive(
            self.cbz_path, ["003.jpg", "005.jpg"], original_page_count=5, dest_path=dest_path
        )
        self.assertTrue(success)

        self.assertTrue(os.path.exists(self.cbz_path))
        self.assertTrue(os.path.exists(dest_path))
        with zipfile.ZipFile(dest_path, 'r') as z:
            self.assertIsNone(z.testzip())
            names = sorted(n for n in z.namelist() if n.lower().endswith('.jpg'))
            self.assertEqual(names, ['001.jpg', '002.jpg', '003.jpg'])
            root = ET.fromstring(z.read('ComicInfo.xml'))
            self.assertEqual(root.find('.//PageCount').text, '3')


if __name__ == '__main__':
    unittest.main()