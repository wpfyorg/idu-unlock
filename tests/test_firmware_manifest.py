import hashlib
import json
import os
import pathlib
import shlex
import shutil
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "firmware" / "manifest.json"


class FirmwareManifestTest(unittest.TestCase):
    """The flashers trust manifest.json blindly, so it has to be well formed."""

    @classmethod
    def setUpClass(cls):
        cls.data = json.loads(MANIFEST.read_text())

    def test_models_present(self):
        self.assertEqual(sorted(self.data["models"]), ["6101", "6j01", "6j11"])

    def test_every_model_has_a_title_and_aliases(self):
        for name, spec in self.data["models"].items():
            with self.subTest(model=name):
                self.assertTrue(spec["title"].startswith("JIDU"))
                self.assertTrue(spec["aliases"])
                self.assertTrue(
                    any(alias.startswith("JIDU" + name.upper()) for alias in spec["aliases"]),
                    f"{name}: no alias names this model itself",
                )

    def test_jidu6711_is_a_6j11_alias(self):
        # flash.sh maps the model to the 6j11 image set, and the flashers check
        # the connected model against these aliases before writing anything.
        self.assertIn("JIDU6711", self.data["models"]["6j11"]["aliases"])

    def test_roles_are_the_ones_the_flashers_ask_for(self):
        for name, spec in self.data["models"].items():
            with self.subTest(model=name):
                roles = set(spec["images"])
                self.assertIn("factory", roles)
                self.assertTrue({"sysupgrade", "initramfs"} & roles)

    def test_flasher_flag_matches_what_has_an_onrouter_script(self):
        for name, spec in self.data["models"].items():
            with self.subTest(model=name):
                script = ROOT / "firmware" / "onrouter" / f"{name}.sh"
                self.assertEqual(spec["flasher"], script.exists())

    def test_images_are_fully_described(self):
        base = self.data["base_url"]
        for name, spec in self.data["models"].items():
            for role, image in spec["images"].items():
                with self.subTest(model=name, role=role):
                    self.assertRegex(image["sha256"], r"^[0-9a-f]{64}$")
                    self.assertGreater(image["size"], 1_000_000)
                    self.assertEqual(image["url"], f"{base}/{image['name']}")
                    self.assertTrue(image["name"].endswith((".bin", ".ubi", ".itb")))
                    self.assertNotIn(" ", image["name"])

    def test_release_url_is_pinned_to_a_tag_not_a_moving_branch(self):
        self.assertRegex(
            self.data["base_url"],
            r"^https://github\.com/wpfyorg/idu-unlock/releases/download/[^/]+$",
        )


class FlashScriptTest(unittest.TestCase):
    """The shell entrypoints must stay runnable and reference real models."""

    def _powershell_for_bash_stub_tests(self):
        if os.name == "nt":
            self.skipTest(
                "PowerShell integration fixtures use Bash ssh/scp stubs; "
                "native Windows could resolve real OpenSSH instead"
            )
        powershell = shutil.which("pwsh") or shutil.which("powershell")
        if not powershell:
            self.skipTest("PowerShell is not installed")
        return powershell

    @unittest.skipIf(os.name == "nt", "Bash integration requires a POSIX host")
    def test_flash_command_passes_url_hostname_to_ssh_flasher(self):
        python = shutil.which("python3")
        if not python:
            self.skipTest("python3 is not installed")

        cases = (
            ("https://192.168.31.1", "192.168.31.1"),
            ("http://192.168.31.1:8080/WCGI", "192.168.31.1"),
            ("https://router.local", "router.local"),
            ("192.168.31.1", "192.168.31.1"),
        )
        for router_url, ssh_host in cases:
            with self.subTest(router_url=router_url), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                fake_bin = root / "bin"
                firmware = root / "firmware"
                fake_bin.mkdir()
                firmware.mkdir()
                shutil.copy2(ROOT / "flash.sh", root / "flash.sh")
                python_stub = fake_bin / "python3"
                python_stub.write_text(
                    "#!/usr/bin/env bash\n"
                    "if [ \"$1\" = '-c' ]; then\n"
                    "  case \"$2\" in *urlparse*) exec \"$REAL_PYTHON\" \"$@\" ;; esac\n"
                    "  exit 0\n"
                    "fi\n"
                    "if [ \"$1\" = '-u' ]; then\n"
                    "  shift; script=$1; shift\n"
                    "  case \"$script\" in */idu.py)\n"
                    "    printf '%s\\n' \"$@\" > \"$DETECT_ARGS\"\n"
                    "    printf 'MODEL=JIDU6101\\nFAMILY=mediatek\\n'\n"
                    "    exit 0 ;;\n"
                    "  esac\n"
                    "fi\n"
                    "exit 90\n"
                )
                os.chmod(python_stub, 0o755)
                flasher = firmware / "fwflash.sh"
                flasher.write_text(
                    "#!/usr/bin/env bash\nprintf '%s\\n' \"$@\" > \"$FLASH_ARGS\"\n"
                )
                os.chmod(flasher, 0o755)

                detect_args = root / "detect.args"
                flash_args = root / "flash.args"
                env = os.environ.copy()
                env.update(
                    PATH=f"{fake_bin}{os.pathsep}{env['PATH']}",
                    REAL_PYTHON=python,
                    DETECT_ARGS=str(detect_args),
                    FLASH_ARGS=str(flash_args),
                    PASSWORD="test-password",
                )
                result = subprocess.run(
                    ["bash", str(root / "flash.sh"), "download", "--router", router_url],
                    text=True,
                    capture_output=True,
                    env=env,
                    cwd=root,
                )

                self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
                self.assertEqual(flash_args.read_text().splitlines()[1:3], ["--router", ssh_host])
                self.assertEqual(
                    detect_args.read_text().splitlines()[0:2], ["--router", router_url]
                )

    def _bash_fixture(self, root):
        firmware = root / "firmware"
        onrouter = firmware / "onrouter"
        cache = root / "cache" / "6101"
        fake_bin = root / "bin"
        onrouter.mkdir(parents=True)
        cache.mkdir(parents=True)
        fake_bin.mkdir()

        # fwflash waits for the interface that carried the stock connection to
        # renumber onto the OpenWrt subnet before it talks to 192.168.1.1, so
        # the fixture has to own that answer instead of the host' real routes.
        (fake_bin / "route").write_text(
            "#!/bin/sh\n"
            'echo "   route to: $3"\n'
            'echo "interface: fixture0"\n'
        )
        (fake_bin / "ifconfig").write_text(
            "#!/bin/sh\n"
            'echo "fixture0: flags=8863<UP,BROADCAST,SMART,RUNNING,SIMPLEX,MULTICAST> mtu 1500"\n'
            'echo "\\tinet 192.168.1.23 netmask 0xffffff00 broadcast 192.168.1.255"\n'
        )
        os.chmod(fake_bin / "route", 0o755)
        os.chmod(fake_bin / "ifconfig", 0o755)

        flasher = firmware / "fwflash.sh"
        shutil.copy2(ROOT / "firmware" / "fwflash.sh", flasher)
        (onrouter / "6101.sh").write_text("#!/bin/sh\nexit 0\n")

        factory = cache / "factory.ubi"
        sysupgrade = cache / "sysupgrade.bin"
        factory.write_bytes(b"factory fixture")
        sysupgrade.write_bytes(b"sysupgrade fixture")

        def image(path):
            return {
                "name": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "size": path.stat().st_size,
                "url": f"https://invalid.example/{path.name}",
            }

        (firmware / "manifest.json").write_text(
            json.dumps(
                {
                    "models": {
                        "6101": {
                            "title": "JIDU6101 test fixture",
                            "aliases": ["JIDU6101"],
                            "flasher": True,
                            "images": {
                                "factory": image(factory),
                                "sysupgrade": image(sysupgrade),
                            },
                        }
                    }
                }
            )
        )
        return flasher, cache.parent, fake_bin

    def _run_bash_fixture(self, flasher, cache, fake_bin, trace):
        env = os.environ.copy()
        env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
        env["TRACE"] = str(trace)
        return subprocess.run(
            ["bash", str(flasher), "6101", "--cache", str(cache), "--yes"],
            text=True,
            capture_output=True,
            env=env,
            cwd=flasher.parent.parent,
        )

    def test_scripts_are_executable_and_syntax_checked_elsewhere(self):
        for name in ("fwflash.sh", "fwflash.ps1"):
            self.assertTrue((ROOT / "firmware" / name).exists())

    def test_onrouter_scripts_guard_the_partition_they_write(self):
        for name in ("6101.sh", "6j01.sh", "6j11.sh"):
            body = (ROOT / "firmware" / "onrouter" / name).read_text()
            with self.subTest(script=name):
                # the partition is looked up, never hard-coded...
                self.assertIn("/proc/mtd", body)
                self.assertNotIn("ubiformat /dev/mtd", body)
                # ...and an empty lookup must stop the script before ubiformat
                self.assertIn('[ -z "$DEV" ]', body)
                # a failed ubiformat must not be followed by fw_setenv + reboot
                self.assertIn("set -e", body)
                self.assertLess(body.index("set -e"), body.index("\nubiformat "))
                # an attached target is not an idle slot: refuse before writing
                # (issue #25: the detach removed /dev/ubi0_6, the env volume)
                self.assertIn("/sys/class/ubi/ubi*/mtd_num", body)
                self.assertLess(body.index("/sys/class/ubi/ubi*/mtd_num"),
                                body.index("\nubiformat "))
                # the environment fw_setenv needs must exist before any write
                self.assertIn("/etc/fw_env.config", body)
                # and the bootcmd write must be read back before rebooting
                self.assertIn("fw_printenv bootcmd", body)

    def test_onrouter_scripts_use_the_exact_uploaded_image(self):
        """A glob over /tmp can pick another model's factory image."""
        for name in ("6101.sh", "6j01.sh", "6j11.sh"):
            body = (ROOT / "firmware" / "onrouter" / name).read_text()
            with self.subTest(script=name):
                self.assertIn("/tmp/jidu-factory.ubi", body)
                self.assertNotIn("ls /tmp/*factory.ubi", body)

    def test_bash_flasher_checks_the_result_of_every_remote_step(self):
        body = (ROOT / "firmware" / "fwflash.sh").read_text()
        self.assertIn("run_must", body)
        self.assertIn("run_until_reboot", body)
        self.assertIn("sysupgrade refused the image", body)

    def test_powershell_native_calls_go_through_the_exit_code_helpers(self):
        """`& ssh ...` returns output, so $rc would be an array, not a status."""
        body = (ROOT / "firmware" / "fwflash.ps1").read_text()
        self.assertNotIn("Invoke-Remote", body)
        for call in ("$rc = Invoke-Ssh", "$rc = Invoke-Scp", "(Test-Ssh "):
            self.assertIn(call, body)
        self.assertEqual(body.count('$payload = $Command + "`n#"'), 3)
        self.assertEqual(body.count("$payload | & ssh @Options $Target 'sh -s'"), 3)
        # output must go to the console, not into the caller's variable
        self.assertEqual(body.count("| Out-Host"), 2)
        # 2>&1 turns native stderr into a terminating error on PowerShell 5.1
        self.assertNotIn("2>&1", body)

    def test_flashers_unlock_the_unit_themselves(self):
        """One command: no separate `./flash.sh unlock` beforehand."""
        sh = (ROOT / "firmware" / "fwflash.sh").read_text()
        ps = (ROOT / "firmware" / "fwflash.ps1").read_text()
        # both hand off to the unlocker in the repo root, with the stock address
        self.assertIn('local unlock_args=(unlock --router "https://$STOCK")', sh)
        self.assertIn('"$UNLOCKER" "${unlock_args[@]}"', sh)
        self.assertIn("unlock --router \"https://$Router\"", ps)
        # the two hosts call out to each other's script, not to a copy
        self.assertIn('UNLOCKER="$HERE/../flash.sh"', sh)
        self.assertIn("'flash.ps1'", ps)
        # the old "unlock first" refusal must not come back
        for body, name in ((sh, "fwflash.sh"), (ps, "fwflash.ps1")):
            with self.subTest(script=name):
                self.assertNotIn("unlock first:", body)
        # a dry run reaches neither the unit nor the unlocker
        self.assertIn("would check root SSH", sh)
        self.assertIn("would check root SSH", ps)

    def test_flashers_isolate_stock_host_keys(self):
        sh = (ROOT / "firmware" / "fwflash.sh").read_text()
        ps = (ROOT / "firmware" / "fwflash.ps1").read_text()
        self.assertIn('UserKnownHostsFile="$STOCK_KNOWN_HOSTS"', sh)
        self.assertIn('UserKnownHostsFile=$stockKh', ps)

    def test_windows_flasher_forwards_the_stock_ssh_key(self):
        ps = (ROOT / "firmware" / "fwflash.ps1").read_text()
        self.assertIn('[string]$Key', ps)
        self.assertIn("--key $Key", ps)
        self.assertIn("'-i', $Key", ps)
        self.assertIn('automatic unlock on Windows needs an RSA key', ps)

    def test_bash_flasher_forwards_the_stock_ssh_key(self):
        sh = (ROOT / "firmware" / "fwflash.sh").read_text()
        self.assertIn('--key)           KEY="$2"', sh)
        self.assertIn('-i "$KEY" -o IdentitiesOnly=yes -o BatchMode=yes', sh)
        self.assertIn('unlock_args+=(--key "$KEY")', sh)

    def test_flashers_verify_the_connected_model_before_uploading(self):
        sh = (ROOT / "firmware" / "fwflash.sh").read_text()
        ps = (ROOT / "firmware" / "fwflash.ps1").read_text()
        for body, name in ((sh, "fwflash.sh"), (ps, "fwflash.ps1")):
            with self.subTest(script=name):
                self.assertIn("/tmp/deviceModel", body)
                self.assertIn("aliases", body)
                self.assertIn("but the selected image set is", body)
        self.assertLess(sh.index("\nverify_connected_model\n"), sh.index("uploading the factory image"))
        self.assertLess(ps.index("but the selected image set is"), ps.index("uploading the factory image"))

    @unittest.skipIf(os.name == "nt", "Bash integration requires a POSIX host")
    def test_bash_flasher_rejects_wrong_model_before_any_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            flasher, cache, fake_bin = self._bash_fixture(root)
            trace = root / "scp.log"

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "for arg in \"$@\"; do last=\"$arg\"; done\n"
                "if [ \"$last\" = 'sh -s' ]; then IFS= read -r last || last=''; fi\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6J01\\n'; exit 0 ;;\n"
                "  *) exit 90 ;;\n"
                "esac\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            os.chmod(fake_bin / "ssh", 0o755)
            os.chmod(fake_bin / "scp", 0o755)

            result = self._run_bash_fixture(flasher, cache, fake_bin, trace)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("connected router is JIDU6J01, but the selected image set is 6101", output)
            self.assertFalse(trace.exists(), "model mismatch must stop before scp")

    @unittest.skipIf(os.name == "nt", "Bash integration requires a POSIX host")
    def test_bash_flasher_refuses_a_wireless_link_before_writing(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            flasher, cache, fake_bin = self._bash_fixture(root)
            trace = root / "scp.log"

            # The fixture route lands on fixture0; claim it is the Wi-Fi port.
            (fake_bin / "networksetup").write_text(
                "#!/bin/sh\n"
                'echo "Hardware Port: Wi-Fi"\n'
                'echo "Device: fixture0"\n'
            )
            os.chmod(fake_bin / "networksetup", 0o755)

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "for arg in \"$@\"; do last=\"$arg\"; done\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6101\\n'; exit 0 ;;\n"
                "  *) exit 90 ;;\n"
                "esac\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            os.chmod(fake_bin / "ssh", 0o755)
            os.chmod(fake_bin / "scp", 0o755)

            result = self._run_bash_fixture(flasher, cache, fake_bin, trace)
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("is a wireless interface", output)
            self.assertIn("connect Ethernet", output)
            self.assertNotIn("uploading the factory image", output)
            self.assertFalse(trace.exists(), "a Wi-Fi link must stop before scp")

    def test_powershell_flasher_rejects_wrong_model_before_any_upload(self):
        powershell = self._powershell_for_bash_stub_tests()

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, cache, fake_bin = self._bash_fixture(root)
            flasher = root / "firmware" / "fwflash.ps1"
            shutil.copy2(ROOT / "firmware" / "fwflash.ps1", flasher)
            trace = root / "scp.log"

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "for arg in \"$@\"; do last=\"$arg\"; done\n"
                "if [ \"$last\" = 'sh -s' ]; then IFS= read -r last || last=''; fi\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6J01\\n'; exit 0 ;;\n"
                "  *) exit 90 ;;\n"
                "esac\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            os.chmod(fake_bin / "ssh", 0o755)
            os.chmod(fake_bin / "scp", 0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
            env["TRACE"] = str(trace)
            result = subprocess.run(
                [powershell, "-NoProfile", "-File", str(flasher), "6101", "-Cache", str(cache), "-Yes"],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            output = result.stdout + result.stderr
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("connected router is JIDU6J01, but the selected image set is 6101", output)
            self.assertFalse(trace.exists(), "model mismatch must stop before scp")

    def test_powershell_flasher_rejects_different_initramfs_before_sysupgrade_upload(self):
        powershell = self._powershell_for_bash_stub_tests()

        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            _, cache, fake_bin = self._bash_fixture(root)
            flasher = root / "firmware" / "fwflash.ps1"
            shutil.copy2(ROOT / "firmware" / "fwflash.ps1", flasher)
            trace = root / "scp.log"
            stock_hash = "d" * 64
            other_hash = "e" * 64

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "target=''\nlast=''\n"
                "for arg in \"$@\"; do case \"$arg\" in root@*) target=\"$arg\" ;; esac; last=\"$arg\"; done\n"
                "if [ \"$last\" = 'sh -s' ]; then IFS= read -r last || last=''; fi\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6101\\n'; exit 0 ;;\n"
                "  'sh /tmp/jidu-flash.sh') exit 255 ;;\n"
                "  'true') exit 0 ;;\n"
                "esac\n"
                "case \"$last\" in *sha256sum*)\n"
                f"  if [ \"$target\" = 'root@192.168.31.1' ]; then printf '{stock_hash}\\n'; else printf '{other_hash}\\n'; fi\n"
                "  exit 0 ;;\n"
                "esac\n"
                "exit 90\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            os.chmod(fake_bin / "ssh", 0o755)
            os.chmod(fake_bin / "scp", 0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
            env["TRACE"] = str(trace)
            result = subprocess.run(
                [powershell, "-NoProfile", "-File", str(flasher), "6101", "-Cache", str(cache), "-Yes"],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            output = result.stdout + result.stderr
            uploads = trace.read_text() if trace.exists() else ""
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("different router; refusing to upload sysupgrade", output)
            self.assertIn("root@192.168.31.1:/tmp/jidu-factory.ubi", uploads)
            self.assertNotIn("root@192.168.1.1:/tmp/sysupgrade.bin", uploads)

    @unittest.skipIf(os.name == "nt", "Bash integration requires a POSIX host")
    def test_bash_flasher_rejects_different_initramfs_before_sysupgrade_upload(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            flasher, cache, fake_bin = self._bash_fixture(root)
            trace = root / "scp.log"

            stock_hash = "a" * 64
            other_hash = "b" * 64
            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "target=''\nlast=''\n"
                "for arg in \"$@\"; do case \"$arg\" in root@*) target=\"$arg\" ;; esac; last=\"$arg\"; done\n"
                "if [ \"$last\" = 'sh -s' ]; then IFS= read -r last || last=''; fi\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6101\\n'; exit 0 ;;\n"
                "  'sh /tmp/jidu-flash.sh') exit 255 ;;\n"
                "  'true') exit 0 ;;\n"
                "esac\n"
                "case \"$last\" in *sha256sum*)\n"
                f"  if [ \"$target\" = 'root@192.168.31.1' ]; then printf '{stock_hash}\\n'; else printf '{other_hash}\\n'; fi\n"
                "  exit 0 ;;\n"
                "esac\n"
                "exit 90\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            os.chmod(fake_bin / "ssh", 0o755)
            os.chmod(fake_bin / "scp", 0o755)

            result = self._run_bash_fixture(flasher, cache, fake_bin, trace)
            output = result.stdout + result.stderr
            uploads = trace.read_text() if trace.exists() else ""
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("different router; refusing to upload sysupgrade", output)
            self.assertIn("root@192.168.31.1:/tmp/jidu-factory.ubi", uploads)
            self.assertNotIn("root@192.168.1.1:/tmp/sysupgrade.bin", uploads)

    @unittest.skipIf(os.name == "nt", "Bash integration requires a POSIX host")
    def test_bash_flasher_requires_persistent_overlay_after_sysupgrade_disconnect(self):
        with tempfile.TemporaryDirectory(prefix="idu overlay; ") as tmp:
            root = pathlib.Path(tmp)
            flasher, cache, fake_bin = self._bash_fixture(root)
            trace = root / "scp.log"
            mounts = root / "mounts"
            mfg_hash = "c" * 64

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "target=''\nlast=''\npayload=''\n"
                "for arg in \"$@\"; do case \"$arg\" in root@*) target=\"$arg\" ;; esac; last=\"$arg\"; done\n"
                "if [ \"$last\" = 'sh -s' ]; then payload=$(cat); last=${payload%%$'\\n'*}; else payload=$last; fi\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6101\\n'; exit 0 ;;\n"
                "  'sh /tmp/jidu-flash.sh') exit 255 ;;\n"
                "  'true') exit 0 ;;\n"
                "  'sysupgrade -n /tmp/sysupgrade.bin') exit ${SYSUPGRADE_RC:-255} ;;\n"
                "  *overlayfs:/overlay*)\n"
                "    payload=${payload//\\/proc\\/mounts/$MOUNTS_FIXTURE}\n"
                "    bash -c \"$payload\"\n"
                "    exit $? ;;\n"
                "esac\n"
                "case \"$last\" in *sha256sum*)\n"
                f"  printf '{mfg_hash}\\n'; exit 0 ;;\n"
                "esac\n"
                "exit 90\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            (fake_bin / "sleep").write_text("#!/usr/bin/env bash\nexit 0\n")
            for command in ("ssh", "scp", "sleep"):
                os.chmod(fake_bin / command, 0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
            env["TRACE"] = str(trace)
            env["MOUNTS_FIXTURE"] = shlex.quote(str(mounts))
            mounts.write_text(
                "/dev/ubi0_1 /overlay ubifs rw,noatime 0 0\n"
                "overlayfs:/tmp/root / overlay rw,lowerdir=/,upperdir=/tmp/root/upper 0 0\n"
            )
            failed = subprocess.run(
                ["bash", str(flasher), "6101", "--cache", str(cache), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("permanent OpenWrt did not come up", failed.stdout + failed.stderr)

            mounts.write_text(
                "/dev/ubi0_1 /overlay ubifs rw,noatime 0 0\n"
                "overlayfs:/overlay / overlay rw,lowerdir=/rom,upperdir=/overlay/upper 0 0\n"
            )
            passed = subprocess.run(
                ["bash", str(flasher), "6101", "--cache", str(cache), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
            self.assertIn("Permanent OpenWrt is up on the same router", passed.stdout)

            # JIDU6101: sysupgrade hands off to ubus and exits 246 when the
            # daemon drops the connection mid-upgrade. That is the reboot, not
            # a refused image, so the run must still reach the overlay check.
            env["SYSUPGRADE_RC"] = "246"
            ubus = subprocess.run(
                ["bash", str(flasher), "6101", "--cache", str(cache), "--yes"],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            self.assertEqual(ubus.returncode, 0, ubus.stdout + ubus.stderr)
            self.assertNotIn("sysupgrade refused the image", ubus.stdout + ubus.stderr)
            self.assertIn("Permanent OpenWrt is up on the same router", ubus.stdout)

    def test_powershell_flasher_requires_persistent_overlay_after_sysupgrade_disconnect(self):
        powershell = self._powershell_for_bash_stub_tests()

        with tempfile.TemporaryDirectory(prefix="idu overlay; ") as tmp:
            root = pathlib.Path(tmp)
            _, cache, fake_bin = self._bash_fixture(root)
            flasher = root / "firmware" / "fwflash.ps1"
            shutil.copy2(ROOT / "firmware" / "fwflash.ps1", flasher)
            trace = root / "scp.log"
            mounts = root / "mounts"
            mfg_hash = "f" * 64

            (fake_bin / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                "last=''\npayload=''\n"
                "for arg in \"$@\"; do last=\"$arg\"; done\n"
                "if [ \"$last\" = 'sh -s' ]; then payload=$(cat); last=${payload%%$'\\n'*}; else payload=$last; fi\n"
                "case \"$last\" in\n"
                "  'cat /proc/mtd >/dev/null') exit 0 ;;\n"
                "  'cat /tmp/deviceModel 2>/dev/null') printf 'JIDU6101\\n'; exit 0 ;;\n"
                "  'sh /tmp/jidu-flash.sh') exit 255 ;;\n"
                "  'true') exit 0 ;;\n"
                "  'sysupgrade -n /tmp/sysupgrade.bin') exit ${SYSUPGRADE_RC:-255} ;;\n"
                "  *overlayfs:/overlay*)\n"
                "    payload=${payload//\\/proc\\/mounts/$MOUNTS_FIXTURE}\n"
                "    bash -c \"$payload\"\n"
                "    exit $? ;;\n"
                "esac\n"
                "case \"$last\" in *sha256sum*)\n"
                f"  printf '{mfg_hash}\\n'; exit 0 ;;\n"
                "esac\n"
                "exit 90\n"
            )
            (fake_bin / "scp").write_text(
                "#!/usr/bin/env bash\nprintf '%s\\n' \"$*\" >> \"$TRACE\"\nexit 0\n"
            )
            os.chmod(fake_bin / "ssh", 0o755)
            os.chmod(fake_bin / "scp", 0o755)

            env = os.environ.copy()
            env["PATH"] = f"{fake_bin}{os.pathsep}{env['PATH']}"
            env["TRACE"] = str(trace)
            env["MOUNTS_FIXTURE"] = shlex.quote(str(mounts))
            quoted_flasher = str(flasher).replace("'", "''")
            quoted_cache = str(cache).replace("'", "''")
            command = (
                "function Start-Sleep { param([int]$Seconds) }; "
                f"& '{quoted_flasher}' 6101 -Cache '{quoted_cache}' -Yes"
            )

            mounts.write_text(
                "/dev/ubi0_1 /overlay ubifs rw,noatime 0 0\n"
                "overlayfs:/tmp/root / overlay rw,lowerdir=/,upperdir=/tmp/root/upper 0 0\n"
            )
            failed = subprocess.run(
                [powershell, "-NoProfile", "-Command", command],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            self.assertNotEqual(failed.returncode, 0)
            self.assertIn("permanent OpenWrt did not come up", failed.stdout + failed.stderr)

            mounts.write_text(
                "/dev/ubi0_1 /overlay ubifs rw,noatime 0 0\n"
                "overlayfs:/overlay / overlay rw,lowerdir=/rom,upperdir=/overlay/upper 0 0\n"
            )
            passed = subprocess.run(
                [powershell, "-NoProfile", "-Command", command],
                text=True,
                capture_output=True,
                env=env,
                cwd=root,
            )
            self.assertEqual(passed.returncode, 0, passed.stdout + passed.stderr)
            self.assertIn("Permanent OpenWrt is up on the same router", passed.stdout)

    def test_flashers_bind_both_openwrt_stages_to_the_stock_router(self):
        sh = (ROOT / "firmware" / "fwflash.sh").read_text()
        ps = (ROOT / "firmware" / "fwflash.ps1").read_text()
        for body, name in ((sh, "fwflash.sh"), (ps, "fwflash.ps1")):
            with self.subTest(script=name):
                self.assertIn("sha256sum", body)
                self.assertIn("MFG", body)
                self.assertIn("different router", body)
                self.assertIn("persistent OpenWrt", body)
                self.assertIn('overlayfs:/overlay / overlay ', body)
                self.assertNotIn('^[^ ]+ /overlay ', body)
                self.assertLess(body.index("different router"), body.index("uploading the permanent sysupgrade"))
                self.assertGreater(body.rindex("persistent OpenWrt"), body.index("sysupgrade -n"))

    def test_onrouter_scripts_are_forced_to_lf_on_checkout(self):
        attrs = (ROOT / ".gitattributes").read_text()
        self.assertIn("firmware/onrouter/*.sh text eol=lf", attrs)

    def test_top_level_bash_launcher_exposes_download_and_flash(self):
        body = (ROOT / "flash.sh").read_text()
        self.assertIn("unlock|backup|download|flash|detect|check", body)
        self.assertIn("run_firmware download", body)
        self.assertIn("run_firmware flash", body)
        self.assertIn('idu backup --outdir "$PWD"', body)
        self.assertIn("firmware/fwflash.sh", body)

    def test_powershell_flasher_is_ascii_so_windows_powershell_5_parses_it(self):
        raw = (ROOT / "firmware" / "fwflash.ps1").read_bytes()
        offenders = sorted({b for b in raw if b > 0x7F})
        self.assertEqual(offenders, [], "non-ASCII bytes break a BOM-less .ps1 on Windows PowerShell 5.1")


class OnRouterGuardBehaviorTest(unittest.TestCase):
    """The guards must stop a flash, not just appear in the text.

    Each on-router script runs against a simulated unit: /proc, /sys, /etc and
    /dev are sandbox directories, every command the script calls is a stub
    that logs the call, and the absolute paths in the script are rewritten
    into the sandbox first.
    """

    @unittest.skipIf(os.name == "nt", "executes the on-router scripts through sh")
    def _simulate(self, name, *, attached, env_exists, bootcmd, active="rootfs"):
        root = pathlib.Path(tempfile.mkdtemp())
        try:
            bin_dir = root / "bin"
            for sub in ("bin", "etc", "proc", "tmp", "dev"):
                (root / sub).mkdir()
            (root / "sys" / "class" / "ubi").mkdir(parents=True)

            if name == "6j11.sh":
                idle = "rootfs_1" if active == "rootfs" else "rootfs"
                target = "23" if idle == "rootfs_1" else "24"
                mtd = ('mtd23: 05000000 00020000 "rootfs_1"\n'
                       'mtd24: 0c000000 00020000 "rootfs"\n')
                (root / "proc" / "cmdline").write_text(f"ubi.mtd={active}\n")
                written = (f"ubi detach; ubi part {idle}; "
                           "ubi read 0x46000000 kernel; bootm 0x46000000")
                mtd_dir = root / "sys" / "class" / "mtd" / f"mtd{target}"
                mtd_dir.mkdir(parents=True)
                (mtd_dir / "offset").write_text("0x1700000\n")
                (mtd_dir / "size").write_text("0x5000000\n")
            else:
                target = "6"
                mtd = ('mtd5: 08c00000 00020000 "ubi"\n'
                       'mtd6: 05a00000 00020000 "ubi2"\n')
                written = ("ubi detach; ubi part ubi2; ubi read 46000000 kernel; "
                           "fdt addr $(fdtcontroladdr); fdt rm /signature; "
                           "bootm 0x46000000")
            (root / "proc" / "mtd").write_text(mtd)

            if attached:
                ubi_dir = root / "sys" / "class" / "ubi" / "ubi0"
                ubi_dir.mkdir()
                (ubi_dir / "mtd_num").write_text(f"{target}\n")

            # indented on purpose: the extraction must tolerate leading blanks
            (root / "etc" / "fw_env.config").write_text(
                f"  {root}/dev/ubi5_0 0x0 0x20000\n")
            if env_exists:
                (root / "dev" / "ubi5_0").write_text("")

            (root / "tmp" / "jidu-factory.ubi").write_bytes(b"image")

            for cmd in ("ubidetach", "ubiformat", "fw_setenv", "sync", "sleep", "reboot"):
                (bin_dir / cmd).write_text(f'#!/bin/sh\necho "{cmd} $*" >> "$LOG"\nexit 0\n')
                os.chmod(bin_dir / cmd, 0o755)
            (bin_dir / "fw_printenv").write_text(
                '#!/bin/sh\necho "fw_printenv $*" >> "$LOG"\n'
                "if [ -n \"$BOOTCMD\" ]; then printf 'bootcmd=%s\\n' \"$BOOTCMD\"; exit 0; fi\n"
                "exit 1\n")
            os.chmod(bin_dir / "fw_printenv", 0o755)

            body = (ROOT / "firmware" / "onrouter" / name).read_text()
            for old, new in (("/proc/cmdline", f"{root}/proc/cmdline"),
                             ("/proc/mtd", f"{root}/proc/mtd"),
                             ("/sys/class/ubi", f"{root}/sys/class/ubi"),
                             ("/sys/class/mtd", f"{root}/sys/class/mtd"),
                             ("/etc/fw_env.config", f"{root}/etc/fw_env.config"),
                             ("/tmp/jidu-factory.ubi", f"{root}/tmp/jidu-factory.ubi"),
                             ("/dev/ubi", f"{root}/dev/ubi")):
                body = body.replace(old, new)
            script = root / "script.sh"
            script.write_text(body)

            log = root / "calls"
            env = dict(os.environ, PATH=f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
                       LOG=str(log),
                       BOOTCMD=written if bootcmd == "written" else (bootcmd or ""))
            result = subprocess.run(["sh", str(script)], env=env,
                                    text=True, capture_output=True, timeout=60)
            calls = log.read_text() if log.exists() else ""
            return result.returncode, result.stdout + result.stderr, calls
        finally:
            shutil.rmtree(root, ignore_errors=True)

    def test_attached_target_refuses_before_formatting(self):
        for name in ("6101.sh", "6j01.sh", "6j11.sh"):
            with self.subTest(script=name):
                rc, out, calls = self._simulate(name, attached=True,
                                                env_exists=True, bootcmd="written")
                self.assertNotEqual(rc, 0)
                self.assertIn("not an idle slot", out)
                self.assertNotIn("ubiformat", calls)

    def test_missing_environment_device_refuses_before_formatting(self):
        for name in ("6101.sh", "6j01.sh", "6j11.sh"):
            with self.subTest(script=name):
                rc, out, calls = self._simulate(name, attached=False,
                                                env_exists=False, bootcmd="written")
                self.assertNotEqual(rc, 0)
                self.assertIn("cannot be written", out)
                self.assertNotIn("ubiformat", calls)

    def test_unread_bootcmd_prevents_the_reboot(self):
        for name in ("6101.sh", "6j01.sh", "6j11.sh"):
            with self.subTest(script=name):
                rc, out, calls = self._simulate(name, attached=False,
                                                env_exists=True, bootcmd=None)
                self.assertNotEqual(rc, 0)
                self.assertIn("not rebooting", out)
                self.assertIn("ubiformat", calls)
                self.assertNotIn("reboot", calls)

    def test_healthy_unit_flashes_and_reboots(self):
        for name in ("6101.sh", "6j01.sh", "6j11.sh"):
            with self.subTest(script=name):
                rc, out, calls = self._simulate(name, attached=False,
                                                env_exists=True, bootcmd="written")
                self.assertEqual(rc, 0, out)
                self.assertIn("ubiformat", calls)
                self.assertIn("fw_setenv", calls)
                self.assertIn("reboot", calls)

    def test_6j11_readback_rejects_a_longer_slot_name(self):
        """A stale bootcmd naming rootfs_1 must not pass as a prefix of rootfs."""
        rc, out, calls = self._simulate("6j11.sh", attached=False, env_exists=True,
                                        bootcmd=("ubi detach; ubi part rootfs_1; "
                                                 "ubi read 0x46000000 kernel; "
                                                 "bootm 0x46000000"),
                                        active="rootfs_1")
        self.assertNotEqual(rc, 0)
        self.assertIn("not rebooting", out)
        self.assertIn("ubiformat", calls)
        self.assertNotIn("reboot", calls)


if __name__ == "__main__":
    unittest.main()
