"""通过真实管理 API 验证托管账户，外部厂商仅返回模拟响应。"""
import asyncio
import json
import unittest
from unittest.mock import patch

from riskapp.integrations.models import management as admin
from riskapp.integrations.models import storage as store
from riskapp.integrations.models import client as models
from tools.support import model_admin as fixture


class ManagedAccounts(unittest.TestCase):
    def setUp(self):
        self.f = fixture.ModelAdminFixture()
        self.addCleanup(self.f.doCleanups)
        self.f.setUp()
        self.f.use_workbench()
        self.post = self.f.post
        self.client = self.f.client
        self.snapshot = store.migrate()
        self.deep = "deepseek-flash"

    def overview(self):
        r = self.client.get("/api/model-admin/overview")
        self.assertEqual(r.status_code, 200)
        return r.json()

    def manage(self, action, provider="deepseek", expected=200, **data):
        return self.post("manage", {"action": action, "provider": provider,
                                    "revision": self.overview()["revision"], **data}, expected)

    def new(self):
        ticket = self.post("discover", fixture.COMPAT)["session_id"]
        self.assertEqual(self.f.probe(ticket)["status"], "passed")
        return self.f.sync(ticket)["provider"]

    def test_activation_and_recovery_in_separate_catalogs(self):
        self.assertEqual(self.overview()["accounts"][0]["models"][0]["state"], "legacy")
        self.assertNotIn("gpt", [a["provider"] for a in self.overview()["accounts"]])
        view = self.manage("enable_account", enabled=False)
        self.assertFalse(view["accounts"][0]["enabled"])
        self.assertIsNone(view["selection"])
        self.assertEqual(self.client.get("/api/models").json(), [])
        with self.assertRaises(models.ModelAccessError):
            models.model_target("deepseek")
        self.manage("enable_account", enabled=True)
        self.manage("enable_model", model=self.deep, enabled=False)
        self.assertIsNone(self.overview()["selection"])
        self.assertEqual(len(self.client.get("/api/models").json()[0]["models"]), 1)
        with self.assertRaises(models.ModelAccessError):
            models.resolve_selection("deepseek", self.deep)
        self.manage("enable_model", model=self.deep, enabled=True)
        self.assertEqual(store.startup(store.migrate())[0]["model"], self.deep)

    def test_preference_validation_and_conflicting_update(self):
        rev = self.overview()["revision"]
        self.manage("set_default", model=self.deep, effort="xhigh", expected=422)
        self.manage("set_default", model=self.deep, effort="low")
        self.post("manage", {"revision": rev, "action": "delete_account", "provider": "deepseek"}, 409)
        self.manage("set_effort", model=self.deep, effort="max")
        self.assertEqual(models.resolve_selection("deepseek")["reasoning_effort"], "max")
        self.assertEqual(self.overview()["selection"]["reasoning_effort"], "max")
        choice = models.resolve_selection("deepseek", "deepseek-v4-pro", "high")
        store.remember(choice)
        self.assertEqual(self.overview()["selection"]["model"], self.deep)
        self.manage("set_mode", mode="last")
        store.remember(choice)
        self.assertEqual(self.overview()["selection"], choice)
        self.manage("enable_model", model=choice["model"], enabled=False)
        self.assertIsNone(self.overview()["selection"])
        self.manage("set_mode", mode="fixed")
        self.assertEqual(self.overview()["selection"]["model"], self.deep)

    def test_no_leaks_in_views_and_export(self):
        p = self.new()
        self.manage("rename", p, name="同一厂商的第二个账户")
        self.manage("rename", p, name=fixture.NEW, expected=422)
        self.manage("rename", p, name="DeepSeek", expected=422)
        row = store.read().state.accounts[p]
        self.assertEqual(row.name, "同一厂商的第二个账户")
        for path in ("model-admin/overview", "model-admin/export", "models"):
            r = self.client.get("/api/" + path)
            self.assertEqual(r.status_code, 200, r.text)
            for entry in (fixture.NEW, fixture.OLD, "dpapi:"):
                self.assertNotIn(entry, r.text)
            if path.endswith("export"):
                for entry in ("checks", "key_version", "tested_at", "binding", "actual_model", p):
                    self.assertNotIn(entry, r.text)
        for path in store.directory().iterdir():
            for entry in (fixture.NEW, fixture.OLD):
                self.assertNotIn(entry.encode(), path.read_bytes())

    def test_foreign_binding_is_blocked_while_disabled(self):
        p = self.new()
        self.manage("enable_account", p, enabled=False)
        count = len(self.f.requests)
        self.post("discover", {"provider": "deepseek", "api_key": fixture.NEW}, 422)
        self.post("discover", {**fixture.COMPAT, "provider": p, "replace_key": True}, 422)
        self.assertEqual(count, len(self.f.requests))

    def test_wrong_revision_blocks_an_earlier_key_probe(self):
        ticket = self.post("discover", {"provider":"deepseek", "replace_key":True, "api_key":fixture.NEW,
                                         "model_id":self.deep})["session_id"]
        self.assertEqual(self.f.probe(ticket, self.deep)["status"], "passed")
        self.manage("rename", name="原账户")
        self.f.probe(ticket, self.deep, 409)
        self.post("sync", {"session_id":ticket, "models":[self.deep], "confirm_updates": True}, 409)
        self.assertEqual(models._key("deepseek"), fixture.OLD)

    def test_rebind_requires_success_and_explicit_confirmation(self):
        ticket = self.post("discover", {"provider":"deepseek", "replace_key":True, "api_key":fixture.NEW,
                                         "model_id":self.deep})["session_id"]
        self.f.reading = "{}"
        self.assertEqual(self.f.probe(ticket,self.deep)["status"], "failed")
        self.f.sync(ticket, self.deep, expected=422)
        self.assertEqual(models._key("deepseek"), fixture.OLD)
        self.f.reading = json.dumps(fixture.READING)
        self.f.probe(ticket, self.deep)
        self.f.sync(ticket, self.deep, expected=422)
        self.post("sync", {"session_id":ticket, "models":[self.deep], "confirm_updates":True})
        self.assertEqual(models._key("deepseek"), fixture.NEW)
        self.assertEqual([m["state"] for m in self.overview()["accounts"][0]["models"]], ["ready","stale"])
        with self.assertRaises(models.ModelAccessError):
            models.resolve_selection("deepseek", "deepseek-v4-pro")
        self.assertEqual(len(models.provider_catalog()[0]["models"]),1)

    def test_export_roundtrip_unbound_cannot_reuse_receipts(self):
        self.manage("set_default", model=self.deep, effort="low")
        exported = self.client.get("/api/model-admin/export").json()
        self.manage("delete_account")
        self.assertEqual(models.provider_catalog(), [])
        body = {"config":exported, "revision":self.overview()["revision"]}
        self.post("import", body)
        self.assertFalse(self.overview()["accounts"])
        view = self.post("import", dict(body, confirm=True))
        self.assertEqual(len(view["accounts"]),1)
        p = view["accounts"][0]["provider"]
        self.assertFalse(view["accounts"][0]["bound"])
        self.assertEqual(view["preferences"]["fixed"]["provider"],p)
        self.assertEqual(view["preferences"]["fixed"]["reasoning_effort"],"low")
        self.assertIsNone(view["selection"])
        self.assertIsNone(models._key(p))
        self.assertEqual(models.provider_catalog(), [])
        self.assertEqual(len(self.f.requests),0)
        exported["accounts"][0]["models"][0]["checks"] = {"planning":"passed"}
        self.post("import", {**body, "revision":view["revision"],"confirm":True}, 422)

    def test_remove_does_not_resurrect_baseline_or_legacy_secret(self):
        self.manage("remove_model", model=self.deep)
        self.assertIsNone(self.overview()["selection"])
        self.manage("remove_model", model="deepseek-v4-pro")
        self.assertEqual(self.overview()["accounts"][0]["models"], [])
        self.assertEqual(models.provider_catalog(), [])
        ticket = self.post("discover", {"provider":"deepseek","model_id":self.deep})["session_id"]
        self.f.probe(ticket, self.deep)
        self.f.sync(ticket, self.deep)
        self.manage("delete_account")
        self.assertFalse(store.migrate().keys)
        self.assertIsNone(models._key("deepseek"))
        self.assertEqual(models.provider_catalog(), [])

    def test_model_drift_stays_blocked_until_reprobe(self):
        p = self.new()
        self.f.actual = "model-changed"
        with self.assertRaisesRegex(models.ModelAccessError,"实际型号"):
            asyncio.run(models.generate_plan(p,goal="模拟",catalog=admin.CATALOG))
        count = len(self.f.requests)
        self.assertEqual(self.overview()["accounts"][-1]["models"][0]["state"], "stale")
        with self.assertRaises(models.ModelAccessError):
            asyncio.run(models.generate_plan(p,goal="模拟",catalog=admin.CATALOG))
        self.assertEqual(count, len(self.f.requests))
        self.assertNotIn(p, [a["provider"] for a in models.provider_catalog()])

    def test_deleted_last_choice_never_switches_to_different_fixed_account(self):
        p = self.new()
        self.manage("set_mode", mode="last")
        store.remember(models.resolve_selection(p))
        after = self.manage("delete_account", p)
        self.assertIsNone(after["selection"])
        self.assertEqual(after["preferences"]["fixed"]["provider"], "deepseek")
        self.assertTrue(after["warning"])

    def test_401_prevents_reuse_and_late_401_does_not_disable_new_version(self):
        self.f.status = 401
        version = store.read().state.accounts["deepseek"].key_version
        with self.assertRaisesRegex(models.ModelAccessError,"重新绑定"):
            asyncio.run(models.generate_plan("deepseek",goal="模拟",catalog=admin.CATALOG))
        self.assertEqual(models.provider_catalog(), [])
        self.assertIn("重新绑定", self.overview()["warning"])
        self.assertIsNone(self.overview()["selection"])
        self.f.status = 200
        ticket = self.post("discover", {"provider":"deepseek","replace_key":True,
                                        "api_key":fixture.NEW,"model_id":self.deep})["session_id"]
        self.f.probe(ticket, self.deep)
        self.post("sync", {"session_id":ticket, "models":[self.deep], "confirm_updates":True})
        store.reject_key("deepseek", version)
        self.assertEqual(models._key("deepseek"),fixture.NEW)

    def test_busy_workbench_rejects_all_managed_writes(self):
        from riskapp.app import app
        with patch.object(app.state, "workers", {self}):
            self.manage("delete_account", expected=409)
            doc = self.client.get("/api/model-admin/export").json()
            self.post("import", {"config":doc,"revision":self.overview()["revision"],"confirm":True},409)
        self.assertTrue(self.overview()["accounts"][0]["bound"])

    def done(self):
        return False
