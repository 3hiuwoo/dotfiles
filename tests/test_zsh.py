"""Check macOS Zsh remote nvitop helper and completion in temporary homes."""

import json
import os
from pathlib import Path
import pty
import select
import shutil
import subprocess
import sys
import tempfile
import time
import unittest


SOURCE = Path(__file__).resolve().parents[1]
ZSH = shutil.which("zsh")
CHEZMOI = shutil.which("chezmoi")


@unittest.skipUnless(ZSH and CHEZMOI, "zsh and chezmoi are required")
class ZshNvitopTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="dotfiles-zsh-test-")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name).resolve()
        self.home = self.root / "home"
        self.home.mkdir()
        self.bin = self.root / "bin"
        self.bin.mkdir()
        self.ssh_log = self.root / "ssh.json"
        self.fzf_log = self.root / "fzf.json"
        self.env = {
            "HOME": str(self.home),
            "PATH": f"{self.bin}:/usr/bin:/bin",
            "TERM": "xterm-256color",
            "LANG": "en_US.UTF-8",
            "SSH_TEST_LOG": str(self.ssh_log),
            "FZF_TEST_LOG": str(self.fzf_log),
        }

    def base(self, platform="darwin"):
        data = {"chezmoi": {"os": platform, "homeDir": str(self.home)}}
        return [
            CHEZMOI, "--source", str(SOURCE), "--destination", str(self.home),
            "--persistent-state", str(self.root / "state"), "--no-tty",
            "--override-data", json.dumps(data),
        ]

    def apply(self, platform="darwin"):
        result = subprocess.run(
            self.base(platform) + ["apply", "--exclude=scripts,externals", "--force"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def stub_python(self, name, code):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{code}\n")
        path.chmod(0o755)
        return path

    def install_fake_ssh(self):
        self.stub_python("ssh", r"""
import json, os, sys
with open(os.environ["SSH_TEST_LOG"], "w") as fh:
    json.dump({"argv": sys.argv[1:]}, fh)
""")

    def run_zsh_interactive(self, script, expect_rc=0):
        master, slave = pty.openpty()
        process = subprocess.Popen(
            [ZSH, "-i", "-c", script],
            env=self.env, stdin=slave, stdout=slave, stderr=slave,
            start_new_session=True,
        )
        os.close(slave)
        output = bytearray()
        deadline = time.monotonic() + 20
        try:
            while time.monotonic() < deadline:
                ready, _, _ = select.select([master], [], [], 0.1)
                if ready:
                    try:
                        chunk = os.read(master, 65536)
                    except OSError:
                        break
                    if not chunk:
                        break
                    output.extend(chunk)
                elif process.poll() is not None:
                    break
            if process.poll() is None:
                process.terminate()
            process.wait(timeout=5)
        finally:
            os.close(master)
        text = output.decode(errors="replace").replace("\r\n", "\n")
        if expect_rc is not None:
            self.assertEqual(process.returncode, expect_rc, text)
        return process.returncode, text

    def test_darwin_deploys_nvitop_helper_and_completion_while_linux_omits_it(self):
        self.apply("darwin")
        self.assertTrue((self.home / ".zshrc").is_file())
        self.assertTrue((self.home / ".zsh/completions/_nvitop").is_file())

        linux_home = self.root / "linux-home"
        linux_home.mkdir()
        linux_base = [
            CHEZMOI, "--source", str(SOURCE), "--destination", str(linux_home),
            "--persistent-state", str(self.root / "linux-state"), "--no-tty",
            "--override-data", json.dumps({"chezmoi": {"os": "linux", "homeDir": str(linux_home)}}),
        ]
        result = subprocess.run(
            linux_base + ["apply", "--exclude=scripts,externals", "--force"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertFalse((linux_home / ".zsh/completions/_nvitop").exists())
        zshrc_linux = subprocess.check_output(
            linux_base + ["execute-template", "--file", str(SOURCE / "dot_zshrc.tmpl")],
            text=True,
        )
        self.assertNotIn("function nvitop()", zshrc_linux)
        self.assertNotIn('alias nv="nvitop"', zshrc_linux)

    def test_ssh_hosts_parsing_follows_includes_and_filters_wildcards(self):
        self.apply("darwin")
        ssh_dir = self.home / ".ssh"
        ssh_dir.mkdir(exist_ok=True)
        (ssh_dir / "config.d").mkdir()
        (ssh_dir / "config").write_text(
            "# comment\n"
            "Include ~/.ssh/config.local\n"
            "Include config.d/*.conf\n"
            "Host gpu-1 gpu-2\n"
            "  HostName 192.0.2.10\n"
            "Host *\n"
            "  ServerAliveInterval 60\n"
            "Host !blocked gpu-? bad* gpu-1\n"
        )
        (ssh_dir / "config.local").write_text("Host=colab1\n")
        (ssh_dir / "config.d/extra.conf").write_text("  host gpu-lab\n")

        _, out = self.run_zsh_interactive('_nvitop_ssh_hosts')
        hosts = [line.strip() for line in out.splitlines() if line.strip()]
        self.assertEqual(hosts, ["gpu-1", "gpu-2", "colab1", "gpu-lab"])

    def test_nv_alias_and_nvitop_forward_args_and_execute_remote_fallbacks(self):
        self.apply("darwin")
        self.install_fake_ssh()

        self.run_zsh_interactive("nv gpu-1 -m full --user 'a b' \"it's\" '$HOME'")
        argv = json.loads(self.ssh_log.read_text())["argv"]
        self.assertEqual(argv[:2], ["-t", "gpu-1"])
        remote_cmd = argv[2]

        # 1) Remote has nvitop in ~/.local/bin
        remote_home = self.root / "remote1"
        local_bin = remote_home / ".local/bin"
        local_bin.mkdir(parents=True)
        nvitop_stub = local_bin / "nvitop"
        nvitop_stub.write_text(
            f"#!{sys.executable}\nimport json, sys; print(json.dumps(['nvitop'] + sys.argv[1:]))\n"
        )
        nvitop_stub.chmod(0o755)
        res = subprocess.run(
            ["/bin/sh", "-c", remote_cmd],
            env={"HOME": str(remote_home), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(
            json.loads(res.stdout),
            ["nvitop", "-m", "full", "--user", "a b", "it's", "$HOME"],
        )

        # 2) Remote lacks nvitop, falls back to uvx nvitop in ~/.local/bin
        remote_home2 = self.root / "remote2"
        local_bin2 = remote_home2 / ".local/bin"
        local_bin2.mkdir(parents=True)
        uvx_stub = local_bin2 / "uvx"
        uvx_stub.write_text(
            f"#!{sys.executable}\nimport json, sys; print(json.dumps(['uvx'] + sys.argv[1:]))\n"
        )
        uvx_stub.chmod(0o755)
        res2 = subprocess.run(
            ["/bin/sh", "-c", remote_cmd],
            env={"HOME": str(remote_home2), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        )
        self.assertEqual(res2.returncode, 0, res2.stderr)
        self.assertEqual(
            json.loads(res2.stdout),
            ["uvx", "nvitop", "-m", "full", "--user", "a b", "it's", "$HOME"],
        )

        # 3) Remote has nvitop in ~/miniforge3/bin
        remote_home3 = self.root / "remote3"
        conda_bin = remote_home3 / "miniforge3/bin"
        conda_bin.mkdir(parents=True)
        conda_nvitop = conda_bin / "nvitop"
        conda_nvitop.write_text(
            f"#!{sys.executable}\nimport json, sys; print(json.dumps(['conda-nvitop'] + sys.argv[1:]))\n"
        )
        conda_nvitop.chmod(0o755)
        res3 = subprocess.run(
            ["/bin/sh", "-c", remote_cmd],
            env={"HOME": str(remote_home3), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        )
        self.assertEqual(res3.returncode, 0, res3.stderr)
        self.assertEqual(
            json.loads(res3.stdout),
            ["conda-nvitop", "-m", "full", "--user", "a b", "it's", "$HOME"],
        )

        # 4) Remote has neither nvitop nor uvx
        remote_home4 = self.root / "remote4"
        remote_home4.mkdir()
        res4 = subprocess.run(
            ["/bin/sh", "-c", remote_cmd],
            env={"HOME": str(remote_home4), "PATH": "/usr/bin:/bin"},
            capture_output=True, text=True,
        )
        self.assertEqual(res4.returncode, 127)
        self.assertIn("nvitop not found", res4.stderr)

    def test_fzf_picker_bypasses_bat_alias_and_forwards_flags(self):
        self.apply("darwin")
        self.install_fake_ssh()
        self.stub_python("bat", "import sys; sys.exit(0)")
        self.stub_python("fzf", r"""
import json, os, sys
if "--zsh" in sys.argv[1:]:
    sys.exit(0)
lines = [line.strip() for line in sys.stdin if line.strip()]
with open(os.environ["FZF_TEST_LOG"], "w") as fh:
    json.dump({"argv": sys.argv[1:], "stdin": lines}, fh)
print(lines[-1])
""")
        (self.home / ".ssh").mkdir(exist_ok=True)
        (self.home / ".ssh/config").write_text("Host alpha\nHost beta\n")

        self.run_zsh_interactive("nv -m compact")
        fzf_call = json.loads(self.fzf_log.read_text())
        self.assertEqual(fzf_call["stdin"], ["alpha", "beta"])
        self.assertNotIn("bat", " ".join(fzf_call["argv"]))

        ssh_call = json.loads(self.ssh_log.read_text())["argv"]
        self.assertEqual(ssh_call[:2], ["-t", "beta"])
        self.assertIn("'-m' 'compact'", ssh_call[2])

    def test_help_flag_and_invalid_host_do_not_call_ssh(self):
        self.apply("darwin")
        self.install_fake_ssh()

        _, out = self.run_zsh_interactive("nvitop -h", expect_rc=0)
        self.assertIn("Usage: nvitop", out)
        self.assertFalse(self.ssh_log.exists())

        rc, out = self.run_zsh_interactive("nvitop -- -badhost", expect_rc=2)
        self.assertEqual(rc, 2)
        self.assertIn("Invalid SSH host", out)
        self.assertFalse(self.ssh_log.exists())

    def test_completion_registers_nvitop_and_nv(self):
        self.apply("darwin")
        _, out = self.run_zsh_interactive('print "$_comps[nvitop]:$_comps[nv]"')
        self.assertIn("_nvitop:_nvitop", out)


if __name__ == "__main__":
    unittest.main(verbosity=2)
