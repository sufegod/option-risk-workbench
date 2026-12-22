"""M17 本机配置的迁移、写入故障、恢复及并发保护。仅用临时目录和虚拟凭据。"""
import json
import os
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from riskapp.integrations.models import storage as store
from riskapp.integrations.models import client as models
from riskapp.integrations.models import providers as provider_catalog


LOCAL = "local_0123456789abcdef"
LEGACY = "fixture-old-deepseek"
WEB_KEY = "fixture-previous-web-account"
REPLACEMENT = "fixture-replacement"


@unittest.skipUnless(os.name == "nt", "模型凭据使用 Windows DPAPI")
class ModelStorageTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.access = self.root / "var" / "model_access.json"
        self.config = self.root / "models.yaml"
        self.config.write_text(
            "deepseek:\n  name: 内置账户\n  default: unit-model\n  models:\n"
            "    - {id: unit-model, name: 单测, efforts: [high], default_effort: high}\n"
            "gpt:\n  name: 未配置\n  default: hidden\n  models:\n"
            "    - {id: hidden, name: 未配置, efforts: [default], default_effort: default}\n",
            encoding="utf-8")
        self.enterContext(patch.object(models, "CONFIG_FILE", self.config))
        self.enterContext(patch.object(models, "ACCESS_FILE", self.access))
        self.enterContext(patch.object(models, "_changed_versions", set()))
        self.env = self.enterContext(patch.object(models, "dotenv_values", return_value={"DEEPSEEK_API_KEY": LEGACY}))
        env = {k: "" for _, names in models.PROVIDERS.values() for k in names}
        self.enterContext(patch.dict(os.environ, env, RISKAPP_DATA_DIR=str(self.root),
                                     RISK_DB_PATH=str(self.root / "test.sqlite3"),
                                     OPENAI_ORG_ID="", OPENAI_PROJECT_ID=""))
        self.local = store.directory()
        self.assertTrue(self.local.is_relative_to(self.root))
        self.state = self.local / store.STATE
        self.vault = self.local / store.VAULT
        self.undo = self.local / store.UNDO
        self.target = models.ModelTarget("gemini", models.PROVIDERS["gemini"][0], WEB_KEY)
        self.item = models.ModelSpec(
            id="unit-gemini", name="网页型号", efforts=["default"], default_effort="default",
            tested_at="2026-12-01T00:00:00+00:00",
            checks={"planning": "passed", "report": "passed", "protocol": provider_catalog.PROTOCOL,
                    "binding": models.check_binding(self.target, "unit-gemini"), "revision": "fixture-v1"})
        models.save_models({LOCAL: models.SavedModels(
            kind="gemini", name="网页账户", models=[self.item], secret=models.protect_key(LOCAL, self.target))})

    def restart(self, *, rename=False):
        # 不传凭据，只允许新进程读取本轮临时目录，也不允许查找 .env。
        code = """
import json, sys
from pathlib import Path
from riskapp.integrations.models import client as models, storage as store
models.ACCESS_FILE = Path(sys.argv[1])
models.CONFIG_FILE = Path(sys.argv[2])
def blocked(*args, **kwargs):
    raise AssertionError("旧配置不应参与恢复")
models.dotenv_values = blocked
with models.model_update():
    data = store.read()
    if sys.argv[3] == "rename":
        data.state.accounts["deepseek"].name = "另一进程"
        store.save(data)
    print(json.dumps([data.state.revision, sorted(p for p in data.state.accounts if data.credential(p))]))
"""
        proc = subprocess.run(
            [sys.executable, "-X", "utf8", "-B", "-c", code, str(self.access), str(self.config),
             "rename" if rename else "read"],
            check=True, timeout=60, capture_output=True)
        revision, accounts = json.loads(proc.stdout)
        self.assertEqual(accounts, ["deepseek", LOCAL])
        return revision

    def test_migrate_once_preserves_ids_receipts_and_source_files(self):
        before = self.config.read_bytes(), self.access.read_bytes()
        snap = store.migrate()
        self.assertEqual(set(snap.state.accounts), {"deepseek", LOCAL})
        self.assertEqual(snap.credential(LOCAL), WEB_KEY)
        self.assertEqual(snap.credential("deepseek"), LEGACY)
        rows = store.catalog(snap, management=True)
        self.assertEqual({a["provider"]: a["models"][0]["state"] for a in rows},
                         {"deepseek": "legacy", LOCAL: "ready"})
        model = snap.state.accounts[LOCAL].models[0]
        self.assertEqual(model.checks["key_version"], snap.state.accounts[LOCAL].key_version)
        self.assertEqual(model.checks["revision"], "fixture-v1")
        self.assertEqual(before, (self.config.read_bytes(), self.access.read_bytes()))
        self.assertNotIn("dpapi:", self.state.read_text(encoding="utf-8"))
        for item in self.local.iterdir():
            if item.is_file():
                for secret in (LEGACY, WEB_KEY):
                    self.assertNotIn(secret.encode(), item.read_bytes())
        self.env.side_effect = AssertionError("重复迁移不能回读旧配置")
        self.assertEqual(store.migrate().state.revision, snap.state.revision)

    def test_failed_first_decryption_leaves_previous_files_in_place(self):
        before = self.access.read_bytes()
        with patch.object(models, "_unprotect_key", side_effect=models.ModelAccessError("不可解密")):
            with self.assertRaises(models.ModelAccessError):
                store.migrate()
        self.assertFalse(store.active())
        self.assertEqual(before, self.access.read_bytes())
        self.assertEqual(store.migrate().credential(LOCAL), WEB_KEY)

    def test_old_stale_marker_cannot_be_revived_by_migration(self):
        marker = models._stale_marker(LOCAL, self.item)
        marker.touch()
        store.migrate()
        marker.unlink()
        snap = store.read()
        row = next(r for r in store.catalog(snap, management=True) if r["provider"] == LOCAL)
        self.assertEqual(row["models"][0]["state"], "stale")
        self.assertNotIn(LOCAL, [r["provider"] for r in models.provider_catalog()])
        with self.assertRaises(models.ModelAccessError):
            models.resolve_selection(LOCAL, self.item.id)

    def test_disabled_or_deleted_accounts_never_use_environment_or_old_file(self):
        snap = store.migrate()
        self.env.side_effect = AssertionError("不应恢复旧凭据")
        os.environ["DEEPSEEK_API_KEY"] = REPLACEMENT
        self.assertEqual(models.model_target("deepseek").key, LEGACY)
        snap.state.accounts["deepseek"].enabled = False
        del snap.state.accounts[LOCAL], snap.keys[LOCAL]
        with models.model_update():
            store.save(snap)
        store.migrate()
        for p in ("deepseek", LOCAL):
            with self.assertRaises(models.ModelAccessError):
                models.model_target(p)
            self.assertFalse(models.provider_status(p)["configured"])
        self.assertEqual(models.provider_catalog(), [])
        self.assertIsNone(store.startup(store.read())[0])
        del snap.state.accounts["deepseek"], snap.keys["deepseek"]
        with models.model_update():
            store.save(snap)
        self.assertFalse(store.migrate().state.accounts)
        self.assertIsNone(models._key("deepseek"))

    def test_new_key_invalidates_both_legacy_eligibility_and_previous_receipt(self):
        snap = store.migrate()
        for p in ("deepseek", LOCAL):
            account = snap.state.accounts[p]
            version = account.key_version
            snap.bind(p, models.ModelTarget(account.kind, account.url, REPLACEMENT + p))
            self.assertNotEqual(version, account.key_version)
            self.assertFalse(store.valid_receipt(p, account, account.models[0]))
            with self.assertRaises(models.ModelAccessError):
                store.selection(snap, p, account.models[0].id, None)

    def interrupt_before_state(self):
        original = os.replace

        def fail(src, dst):
            if Path(dst) == self.state:
                raise PermissionError("模拟密文已提交，配置文件暂不可写")
            return original(src, dst)

        return patch.object(os, "replace", side_effect=fail)

    def test_first_migration_interrupted_replays_verified_pair(self):
        with self.interrupt_before_state(), self.assertRaises(models.ModelAccessError):
            store.migrate()
        self.assertTrue(self.undo.exists() and self.vault.exists())
        self.assertFalse(self.state.exists())
        revision = self.restart()
        self.assertEqual(store.read().state.revision, revision)
        self.assertEqual(store.read().credential("deepseek"), LEGACY)
        self.assertFalse(self.undo.exists())

    def test_interrupted_rekey_recovers_both_old_files_after_restart(self):
        snap = store.migrate()
        rev = snap.state.revision
        old_state, old_vault = self.state.read_bytes(), self.vault.read_bytes()
        snap.bind(LOCAL, models.ModelTarget("gemini", self.target.endpoint, REPLACEMENT))
        snap.state.accounts[LOCAL].name = "未完成更改"
        with models.model_update(), self.interrupt_before_state(), self.assertRaises(models.ModelAccessError):
            store.save(snap)
        self.assertEqual(self.state.read_bytes(), old_state)
        self.assertNotEqual(self.vault.read_bytes(), old_vault)
        self.assertTrue(self.undo.exists())
        self.assertEqual(self.restart(), rev)
        self.assertEqual((self.state.read_bytes(), self.vault.read_bytes()), (old_state, old_vault))
        self.assertEqual(models.model_target(LOCAL).key, WEB_KEY)
        self.assertFalse(self.undo.exists())

    def test_manual_edits_and_missing_vault_do_not_fall_back(self):
        store.migrate()
        self.env.side_effect = AssertionError("配置损坏不能回读旧文件")
        for path, change in [
            (self.state, lambda d: d["accounts"][LOCAL]["models"][0]["checks"].update(report="tampered")),
            (self.vault, lambda d: d["credentials"].update({LOCAL: d["credentials"]["deepseek"]})),
            (self.vault, lambda d: d.update(revision="wrong")),
        ]:
            with self.subTest(file=path.name):
                old = path.read_bytes()
                doc = json.loads(old)
                change(doc)
                path.write_text(json.dumps(doc), encoding="utf-8")
                with self.assertRaises(models.ModelAccessError):
                    models.model_target(LOCAL)
                path.write_bytes(old)
        self.vault.unlink()
        self.state.unlink()
        self.assertTrue(store.active())
        with self.assertRaises(models.ModelAccessError):
            store.migrate()

    def test_stale_writer_cannot_overwrite_new_process_revision(self):
        old = store.migrate()
        updated_rev = self.restart(rename=True)
        self.assertNotEqual(old.state.revision, updated_rev)
        old.state.accounts["deepseek"].name = "迟到的旧编辑"
        with models.model_update(), self.assertRaises(models.ModelAccessError):
            store.save(old)
        snap = store.read()
        self.assertEqual(snap.state.revision, updated_rev)
        self.assertEqual(snap.state.accounts["deepseek"].name, "另一进程")
