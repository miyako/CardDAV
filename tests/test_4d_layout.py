import importlib.util
from pathlib import Path
import sys
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))
SPEC = importlib.util.spec_from_file_location("test_4d", ROOT / "scripts/test_4d.py")
TEST_4D = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(TEST_4D)


class ContentsRuntimeViewTests(unittest.TestCase):
    def make_package(self, root):
        package = root / "Components/CardDAV.4dbase"
        contents = package / "Contents"
        (contents / "Resources/bin/macOS").mkdir(parents=True)
        (contents / "Libraries").mkdir()
        (contents / "CardDAV.4DZ").write_bytes(b"compiled-component")
        (contents / "Resources/bin/macOS/carddav").write_bytes(b"native-helper")
        (contents / "Libraries/lib4d-arm64.dylib").write_bytes(b"runtime-library")
        (contents / "Info.plist").write_bytes(b"plist")
        return package

    def test_stage_preserves_archived_bytes_and_removes_duplicate(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = self.make_package(root)
            contents = package / "Contents"
            archived = {p.relative_to(contents).as_posix(): p.read_bytes()
                        for p in contents.rglob("*") if p.is_file()}
            self.assertTrue(TEST_4D._stage_contents_runtime(package, "CardDAV.4DZ"))
            self.assertFalse(package.exists())
            self.assertEqual((root / "Components/CardDAV.4DZ").read_bytes(),
                             archived["CardDAV.4DZ"])
            for relative in ("Resources/bin/macOS/carddav", "Libraries/lib4d-arm64.dylib"):
                self.assertEqual((root / "Components" / relative).read_bytes(), archived[relative])

    def test_legacy_package_is_unchanged(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            package = root / "Components/CardDAV.4dbase"
            (package / "Resources").mkdir(parents=True)
            (package / "Libraries").mkdir()
            (package / "CardDAV.4DZ").write_bytes(b"compiled-component")
            self.assertFalse(TEST_4D._stage_contents_runtime(package, "CardDAV.4DZ"))
            self.assertTrue(package.is_dir())
            self.assertEqual((package / "CardDAV.4DZ").read_bytes(), b"compiled-component")

    def test_changed_or_missing_runtime_files_are_rejected(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            source = root / "source"
            destination = root / "destination"
            source.mkdir()
            destination.mkdir()
            (source / "payload").write_bytes(b"expected")
            (destination / "payload").write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "bytes differ"):
                TEST_4D._assert_same_tree(source, destination)
            (destination / "payload").write_bytes(b"expected")
            (destination / "extra").write_bytes(b"unexpected")
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                TEST_4D._assert_same_tree(source, destination)
            package = self.make_package(root)
            (package / "Contents/Libraries/lib4d-arm64.dylib").unlink()
            (package / "Contents/Libraries").rmdir()
            with self.assertRaisesRegex(ValueError, "requires compiled component"):
                TEST_4D._stage_contents_runtime(package, "CardDAV.4DZ")


if __name__ == "__main__":
    unittest.main()
