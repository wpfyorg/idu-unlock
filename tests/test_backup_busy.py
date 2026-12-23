import os
import tempfile
import unittest
from unittest import mock

import idu


class FakeShell:
    """Minimal Shell stand-in for backup(): fetch() writes or raises."""

    def __init__(self, failing=None):
        self.failing = set(failing or ())
        self.fetched = []

    def run(self, command, check=True):
        return ""

    def fetch(self, remote, local):
        self.fetched.append(remote)
        if remote in self.failing:
            with open(local, "wb"):
                pass
            raise idu.IduError(
                f"read {remote} failed: cat: can't open '{remote}': Resource busy")
        with open(local, "wb") as handle:
            handle.write(b"\0" * 16)


class BusyPartitionBackupTest(unittest.TestCase):
    """A raw mtd read of a mounted/attached partition answers EBUSY. The backup
    must keep the partitions after it instead of aborting the whole run."""

    PARTS = (
        # the MFG block is fetched first (staged) and copied into the backup later
        idu.Partition("mtd1", 0x1000, "MFG"),
        idu.Partition("mtd2", 0x2000, "rootfs_data"),
        idu.Partition("mtd3", 0x3000, "misc"),
        idu.Partition("mtd4", 0x4000, "usr_partitions"),
    )

    def _backup(self, shell):
        with tempfile.TemporaryDirectory() as out, \
                mock.patch.object(idu, "read_partitions", return_value=list(self.PARTS)), \
                mock.patch.object(idu, "read_model_and_serial",
                                  return_value=("JIDU6111", "RARHGHKSQ041402")), \
                mock.patch.object(idu, "parse_mfg_blob",
                                  return_value={"device_model": "JIDU6111"}):
            root = idu.backup(shell, out)
            return root, sorted(os.listdir(os.path.join(root, "backup")))

    def test_busy_partition_is_skipped_and_later_partitions_are_saved(self):
        shell = FakeShell(failing={"/dev/mtd2"})
        root, files = self._backup(shell)
        self.assertEqual(os.path.basename(root), "JIDU6111-RARHGHKSQ041402")
        self.assertEqual(files, ["mtd1_MFG.bin", "mtd3_misc.bin",
                                 "mtd4_usr_partitions.bin"])
        self.assertIn("/dev/mtd2", shell.fetched)  # attempted, got EBUSY, skipped
        self.assertIn("/dev/mtd3", shell.fetched)
        self.assertIn("/dev/mtd4", shell.fetched)

    def test_other_read_errors_still_abort_the_backup(self):
        shell = FakeShell()

        def explode(remote, local):
            raise idu.IduError(
                f"read {remote} failed: cat: can't open '{remote}': No such device")

        shell.fetch = explode
        with self.assertRaises(idu.IduError):
            self._backup(shell)


if __name__ == "__main__":
    unittest.main()
