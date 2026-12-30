"""Compatibility changes affect only APM-owned, unmodified pstack entries."""
import copy
import hashlib
import importlib.util
import json
from pathlib import Path
import shlex
import subprocess
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("pstack_hooks", ROOT / "scripts/apm-pstack-hooks.py")
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)


class PstackHookCompatibilityTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="pstack hooks '")
        self.addCleanup(self.temp.cleanup)
        self.home = Path(self.temp.name).resolve()
        self.package = self.home / "package with spaces"
        self.script = b"#!/bin/sh\nprintf '%s' \"$CLAUDE_PLUGIN_ROOT\"\n"
        hashes = {}
        for relative in module.HASHES:
            path = self.package / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            data = self.script if relative.endswith("session-start.sh") else b"inert fixture"
            path.write_bytes(data)
            hashes[relative] = hashlib.sha256(data).hexdigest()
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.parent.mkdir()
        manifest.write_text('{"name":"pstack","version":"0.9.114"}')
        self.addCleanup(patch.stopall)
        patch.object(module, "HASHES", hashes).start()
        self.updated_script = self.script + b"# reviewed update\n"
        patch.object(module, "HASHES_09126", {
            **hashes,
            "hooks/session-start.sh": hashlib.sha256(self.updated_script).hexdigest(),
        }).start()
        self.latest_script = self.updated_script + b"# reviewed 0.9.129 update\n"
        patch.object(module, "HASHES_09129", {
            **hashes,
            "hooks/session-start.sh": hashlib.sha256(self.latest_script).hexdigest(),
        }).start()
        self.next_script = self.latest_script + b"# reviewed 0.9.130 update\n"
        patch.object(module, "HASHES_09130", {
            **hashes,
            "hooks/session-start.sh": hashlib.sha256(self.next_script).hexdigest(),
        }).start()
        self.new_script = self.next_script + b"# reviewed 0.9.137 update\n"
        patch.object(module, "HASHES_09137", {
            **hashes,
            "hooks/session-start.sh": hashlib.sha256(self.new_script).hexdigest(),
        }).start()
        self.current_script = self.new_script + b"# reviewed 0.9.145 update\n"
        patch.object(module, "HASHES_09145", {
            **hashes,
            "hooks/session-start.sh": hashlib.sha256(self.current_script).hexdigest(),
        }).start()
        self.routing_script = self.current_script + b"# reviewed 0.9.146 update\n"
        patch.object(module, "HASHES_09146", {
            **hashes,
            "hooks/session-start.sh": hashlib.sha256(self.routing_script).hexdigest(),
        }).start()
        self.unrelated = {"matcher": "startup", "hooks": [{"type": "command", "command": "unrelated-do-not-run"}]}
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            folder = self.home / ("." + runtime)
            exported = folder / "hooks/pstack/hooks/session-start.sh"
            exported.parent.mkdir(parents=True)
            exported.write_bytes(self.script)
            exported.chmod(0o700)
            entry = {"matcher": "startup|resume|clear|compact", "hooks": [{"type": "command", "command": f'"{exported}" {runtime}'}]}
            (folder / filename).write_text(json.dumps({"unrelated": {"enabled": False}, "hooks": {"SessionStart": [self.unrelated, entry], "Stop": [self.unrelated]}}))
            owned = {**copy.deepcopy(entry), "_apm_source": module.SOURCE}
            (folder / "apm-hooks.json").write_text(json.dumps({"SessionStart": [{**self.unrelated, "_apm_source": "unrelated"}, owned]}))

    def apply(self):
        for path, content in module.plan(self.home, self.package):
            path.write_text(json.dumps(content))

    def test_supplies_root_without_executing_hooks_and_is_idempotent(self):
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}
        changes = module.plan(self.home, self.package)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})
        self.assertEqual(4, len(changes))

        self.apply()

        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual({"enabled": False}, document["unrelated"])
            self.assertEqual([self.unrelated], document["hooks"]["Stop"])
            self.assertEqual(self.unrelated, document["hooks"]["SessionStart"][0])
            command = document["hooks"]["SessionStart"][1]["hooks"][0]["command"]
            run = subprocess.run(["/bin/sh", "-c", command], capture_output=True, text=True, timeout=5)
            self.assertEqual(0, run.returncode, run.stderr)
            self.assertEqual(str(self.package), run.stdout)

    def test_unknown_source_or_modified_export_fails_without_writing(self):
        (self.package / "hooks/session-start.sh").write_text("changed upstream")
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}
        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_updated_plugin_preserves_hook_status_and_ownership(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.120"}')
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            for name in (filename, "apm-hooks.json"):
                path = self.home / ("." + runtime) / name
                document = json.loads(path.read_text())
                entries = document["SessionStart"] if name == "apm-hooks.json" else document["hooks"]["SessionStart"]
                entries[1]["hooks"][0]["statusMessage"] = "Loading pstack routing"
                path.write_text(json.dumps(document))

        self.apply()

        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual("Loading pstack routing", document["hooks"]["SessionStart"][1]["hooks"][0]["statusMessage"])

    def test_unreviewed_version_fails_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.121"}')
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "expected reviewed pstack"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 新版のversionと旧版ソースが混在した状態では設定を変更しない。
    def test_09126_rejects_old_source_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.126"}')
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        # Assert
        # 拒否時は所有記録と公開設定のどちらも書き換えない。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 本体だけ新版になり展開hookが旧版のままなら設定を変更しない。
    def test_09126_rejects_old_export_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.126"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.updated_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        # Assert
        # 不完全な展開から既存の設定を更新しない。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 正常系: ソースと展開hookが新版なら既存の補正済み設定をそのまま使える。
    def test_09126_preserves_existing_corrected_configuration(self):
        # Arrange
        self.apply()
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.126"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.updated_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.updated_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        changes = module.plan(self.home, self.package)

        # Assert
        # 同じ補正を再計画しても設定や所有記録に変更が生じない。
        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_codex_only_ownership_leaves_unrelated_claude_settings_untouched(self):
        settings = self.home / ".claude/settings.json"
        settings.write_text(json.dumps({"hooks": {"SessionStart": [self.unrelated]}}))
        (self.home / ".claude/apm-hooks.json").unlink()
        (self.home / ".claude/hooks/pstack/hooks/session-start.sh").unlink()
        before = settings.read_bytes()

        changes = module.plan(self.home, self.package)
        self.assertEqual({self.home / ".codex/hooks.json", self.home / ".codex/apm-hooks.json"}, {path for path, _ in changes})
        self.apply()

        self.assertEqual(before, settings.read_bytes())
        self.assertEqual([], module.plan(self.home, self.package))

    # 異常系: 新版のversionと0.9.126ソースが混在しても設定を変更しない。
    def test_09129_rejects_09126_source_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.129"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.updated_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        # Assert
        # 既知の旧版hashでも、新版との混在は許可しない。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 新版ソースに旧版の展開hookが残っていれば設定を変更しない。
    def test_09129_rejects_09126_export_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.129"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.updated_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        # Assert
        # 展開が不完全な状態では、設定と所有記録の両方を保つ。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 正常系: 0.9.126から本体と展開hookが更新されても既存補正を保つ。
    def test_09129_accepts_upgrade_from_09126_and_preserves_configuration(self):
        # Arrange
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.126"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.updated_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.updated_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.129"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.latest_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        changes = module.plan(self.home, self.package)

        # Assert
        # 同じ補正を再適用せず、既存のhookと所有記録を維持する。
        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 新版のversionと0.9.129ソースが混在しても設定を変更しない。
    def test_09130_rejects_09129_source_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.130"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        # Assert
        # 既知の旧版hashでも、新版との混在は許可しない。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 新版ソースに旧版の展開hookが残っていれば設定を変更しない。
    def test_09130_rejects_09129_export_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.130"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.latest_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        # Assert
        # 展開が不完全な状態では、設定と所有記録の両方を保つ。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 正常系: 0.9.129から本体と展開hookが更新されても既存補正を保つ。
    def test_09130_accepts_upgrade_from_09129_and_preserves_configuration(self):
        # Arrange
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.129"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.latest_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.130"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.next_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        changes = module.plan(self.home, self.package)

        # Assert
        # 同じ補正を再適用せず、既存のhookと所有記録を維持する。
        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 正常系: 0.9.132でも検証済みの0.9.130 hookを補正し、再適用は不要になる。
    def test_09132_supplies_root_for_unchanged_reviewed_hooks(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.132"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.next_script)

        # Act
        self.apply()

        # Assert
        # 両runtimeの補正と所有記録が一致し、無関係なhookは保持される。
        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual(self.unrelated, document["hooks"]["SessionStart"][0])
            command = document["hooks"]["SessionStart"][1]["hooks"][0]["command"]
            self.assertTrue(command.startswith("env CLAUDE_PLUGIN_ROOT="))

    # 正常系: hookが変わらない0.9.130からの更新では設定を再変更しない。
    def test_09130_to_09132_preserves_existing_corrected_configuration(self):
        # Arrange
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.130"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.next_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.132"}')
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        changes = module.plan(self.home, self.package)

        # Assert
        # 公開設定と所有記録のバイト列を保持する。
        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 0.9.132のsourceが検証済みhashと違えば全設定を保持して拒否する。
    def test_09132_rejects_unreviewed_source_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.132"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        # Assert
        # 新版を許可しても旧版のsource混在を許さない。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    # 異常系: 0.9.132のsourceが正しくても展開hookが異なれば設定を変更しない。
    def test_09132_rejects_unreviewed_export_without_writing(self):
        # Arrange
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.132"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        # Act
        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        # Assert
        # 不完全な展開で公開設定と所有記録を更新しない。
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09133_supplies_root_for_unchanged_reviewed_hooks(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.133"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.next_script)

        self.apply()

        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual(self.unrelated, document["hooks"]["SessionStart"][0])
            command = document["hooks"]["SessionStart"][1]["hooks"][0]["command"]
            self.assertTrue(command.startswith("env CLAUDE_PLUGIN_ROOT="))

    def test_09132_to_09133_preserves_existing_corrected_configuration(self):
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.132"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.next_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.133"}')
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        changes = module.plan(self.home, self.package)

        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09133_rejects_unreviewed_source_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.133"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09133_rejects_unreviewed_export_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.133"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09137_supplies_root_for_unchanged_reviewed_hooks(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.137"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.new_script)

        self.apply()

        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual(self.unrelated, document["hooks"]["SessionStart"][0])
            command = document["hooks"]["SessionStart"][1]["hooks"][0]["command"]
            self.assertTrue(command.startswith("env CLAUDE_PLUGIN_ROOT="))

    def test_09138_supplies_root_for_unchanged_reviewed_hooks(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.138"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.new_script)

        self.apply()

        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual(self.unrelated, document["hooks"]["SessionStart"][0])
            command = document["hooks"]["SessionStart"][1]["hooks"][0]["command"]
            self.assertTrue(command.startswith("env CLAUDE_PLUGIN_ROOT="))

    def test_09143_supplies_root_for_unchanged_reviewed_hooks(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.143"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.new_script)

        self.apply()

        self.assertEqual([], module.plan(self.home, self.package))
        for runtime, filename in (("codex", "hooks.json"), ("claude", "settings.json")):
            document = json.loads((self.home / ("." + runtime) / filename).read_text())
            self.assertEqual(self.unrelated, document["hooks"]["SessionStart"][0])
            command = document["hooks"]["SessionStart"][1]["hooks"][0]["command"]
            self.assertTrue(command.startswith("env CLAUDE_PLUGIN_ROOT="))

    def test_09145_upgrade_preserves_existing_corrected_configuration(self):
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.143"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.new_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.145"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.current_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.current_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        changes = module.plan(self.home, self.package)

        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09145_rejects_old_source_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.145"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09145_rejects_old_export_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.145"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.current_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.new_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09149_upgrade_preserves_existing_corrected_configuration(self):
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.145"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.current_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.current_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.149"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.routing_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.routing_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        changes = module.plan(self.home, self.package)

        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09178_supplies_root_for_codex_fork_hook(self):
        self.assert_supplies_root_for_codex_fork_hook("0.9.178")

    def test_09179_supplies_root_for_codex_fork_hook(self):
        self.assert_supplies_root_for_codex_fork_hook("0.9.179")

    def test_09181_supplies_root_for_codex_fork_hook(self):
        self.assert_supplies_root_for_codex_fork_hook("0.9.181")

    def test_supplies_root_for_codex_fork_hook_09184(self):
        self.assert_supplies_root_for_codex_fork_hook("0.9.184")

    def test_supplies_root_for_codex_fork_hook_09185(self):
        self.assert_supplies_root_for_codex_fork_hook("0.9.185")

    def test_supplies_root_for_codex_fork_hook_09188(self):
        self.assert_supplies_root_for_codex_fork_hook("0.9.188")

    def test_supplies_root_for_codex_fork_hook_100(self):
        self.assert_supplies_root_for_codex_fork_hook("1.0.0")

    def test_supplies_root_for_codex_fork_hook_101(self):
        self.assert_supplies_root_for_codex_fork_hook("1.0.1")

    def test_supplies_root_for_codex_fork_hook_102(self):
        self.assert_supplies_root_for_codex_fork_hook("1.0.2")

    def test_supplies_root_for_codex_fork_hook_103(self):
        self.assert_supplies_root_for_codex_fork_hook("1.0.3")

    def test_supplies_root_for_codex_fork_hook_104(self):
        self.assert_supplies_root_for_codex_fork_hook("1.0.4")

    def assert_supplies_root_for_codex_fork_hook(self, version):
        hook = "hooks/session-start.sh"
        sheet = "skills/setup-pstack/scripts/read-sheet.sh"
        (self.package / ".claude-plugin/plugin.json").write_text(json.dumps({"name": "pstack", "version": version}))
        (self.package / sheet).write_bytes(b"updated sheet parser")
        exported = self.home / ".codex/hooks/pstack" / hook
        config = self.home / ".codex/hooks.json"
        sidecar = self.home / ".codex/apm-hooks.json"
        for file, entry in ((config, ("hooks", "SessionStart")), (sidecar, ("SessionStart",))):
            data = json.loads(file.read_text())
            entries = data
            for key in entry:
                entries = entries[key]
            entries[1]["matcher"] += "|fork"
            file.write_text(json.dumps(data))
        claude = self.home / ".claude/settings.json"
        claude_sidecar = self.home / ".claude/apm-hooks.json"
        owners = json.loads(claude_sidecar.read_text())
        owners["SessionStart"].pop()
        claude_sidecar.write_text(json.dumps(owners))
        before = claude.read_bytes()
        hashes = {**module.HASHES, hook: hashlib.sha256(exported.read_bytes()).hexdigest(),
                  sheet: hashlib.sha256((self.package / sheet).read_bytes()).hexdigest()}

        with patch.object(module, "HASHES_09188" if version in ("0.9.188", "1.0.0", "1.0.1", "1.0.2", "1.0.3", "1.0.4") else "HASHES_09178", hashes):
            self.apply()
            self.assertEqual([], module.plan(self.home, self.package))

        self.assertEqual(before, claude.read_bytes())
        self.assertEqual(self.unrelated, json.loads(config.read_text())["hooks"]["SessionStart"][0])

    def test_09149_rejects_old_source_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.149"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.current_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09149_rejects_old_export_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.149"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.routing_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.current_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09133_to_09137_preserves_existing_corrected_configuration(self):
        manifest = self.package / ".claude-plugin/plugin.json"
        manifest.write_text('{"name":"pstack","version":"0.9.133"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.next_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.next_script)
        self.apply()
        manifest.write_text('{"name":"pstack","version":"0.9.137"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        for runtime in ("codex", "claude"):
            (self.home / ("." + runtime) / "hooks/pstack/hooks/session-start.sh").write_bytes(self.new_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        changes = module.plan(self.home, self.package)

        self.assertEqual([], changes)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09137_rejects_unreviewed_source_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.137"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.latest_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "source changed"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_09137_rejects_unreviewed_export_without_writing(self):
        (self.package / ".claude-plugin/plugin.json").write_text('{"name":"pstack","version":"0.9.137"}')
        (self.package / "hooks/session-start.sh").write_bytes(self.new_script)
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}

        with self.assertRaisesRegex(ValueError, "modified codex exported hook"):
            module.plan(self.home, self.package)

        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_modified_command_preserves_user_changes_and_prevents_all_writes(self):
        path = self.home / ".claude/settings.json"
        data = json.loads(path.read_text())
        data["hooks"]["SessionStart"][1]["hooks"][0]["command"] = "custom-user-command"
        path.write_text(json.dumps(data))
        before = {p: p.read_bytes() for p in self.home.rglob("*.json")}
        with self.assertRaisesRegex(ValueError, "differs from APM ownership"):
            module.plan(self.home, self.package)
        self.assertEqual(before, {p: p.read_bytes() for p in self.home.rglob("*.json")})

    def test_partial_config_first_write_is_recoverable(self):
        path, content = module.plan(self.home, self.package)[0]
        path.write_text(json.dumps(content))
        self.apply()
        self.assertEqual([], module.plan(self.home, self.package))

    def test_custom_claude_config_directory_is_updated_instead_of_default(self):
        custom = self.home / "custom claude"
        (self.home / ".claude").rename(custom)
        exported = custom / "hooks/pstack/hooks/session-start.sh"
        for filename in ("settings.json", "apm-hooks.json"):
            path = custom / filename
            path.write_text(path.read_text().replace(str(self.home / ".claude/hooks/pstack/hooks/session-start.sh"), str(exported)))
        changes = module.plan(self.home, self.package, claude_config_dir=str(custom))
        self.assertEqual({custom / "settings.json", custom / "apm-hooks.json"}, {path for path, _ in changes if path.parent == custom})
        self.assertFalse((self.home / ".claude").exists())

    def test_missing_pstack_ownership_does_not_report_success(self):
        with self.assertRaisesRegex(ValueError, "exports missing"):
            module.plan(self.home, self.package, source="absent")


if __name__ == "__main__":
    unittest.main()
