"""M30 网页汇总目录。主分析的原有接口及工具白名单必须保持独立。"""
import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from riskapp.agent import skill_loader as skill_catalog
from riskapp.app import app
from riskapp.integrations.mcp.client import BUILTIN_TITLES, GatewayClient
from riskapp.integrations.mcp.qa_tools import HISTORY, SCENARIO
from riskapp.agent.skill_loader import NAMES, TOOL_DETAILS

SKILLS = "/api/skills"
TOOLS = "/api/gateway/tools"
QA = {"report_qa": [], "historical_statistics": [HISTORY], "scenario_analysis": [SCENARIO]}
FOREIGN = "ext_sample__history_stats"


def snapshot():
    names = list(BUILTIN_TITLES) + [FOREIGN]
    services = {}
    for alias in names:
        service = alias.split("__", 1)[0]
        row = services.setdefault(service, {
            "enabled": True, "status": "online", "timeout": 15, "external": service.startswith("ext_"),
            "url": "http://127.0.0.1:9999/mcp", "discovered": {},
        })
        row["discovered"][alias] = "服务端说明不得进入公开目录"
    return {"revision": "1" * 64, "checked_at": "2026-12-18T01:02:00Z", "directory_version": 2,
            "services": services, "allowlist": names.copy(), "tools": names.copy()}


class WorkbenchDirectoryTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = folder / "skills"
        shutil.copytree(skill_catalog.ROOT, self.root)
        self.enterContext(patch.object(skill_catalog, "ROOT", self.root))
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(folder), GATEWAY_API_KEY="test-only",
                                     GATEWAY_URL="http://127.0.0.1:8770/mcp"))
        self.raw = snapshot()
        self.admin = self.enterContext(patch.object(GatewayClient, "_admin", return_value=self.raw))
        self.client = TestClient(app, base_url="http://127.0.0.1")
        self.addCleanup(self.client.close)

    def directory(self, url):
        r = self.client.get(url, params={"scope": "all"})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.headers.get("cache-control"), "no-store")
        return r.json()

    def test_both_scopes_match_skill_files_and_cross_references(self):
        skills = self.directory(SKILLS)
        self.admin.assert_not_called()
        tools = self.directory(TOOLS)
        self.admin.assert_awaited_once_with("GET", "status?builtin=1")
        self.assertEqual(skills["warnings"] + tools["warnings"], [])
        self.assertEqual([s["id"] for s in skills["items"]], [*NAMES, *QA])
        self.assertEqual([s["name"] for s in tools["items"]], [*TOOL_DETAILS, HISTORY, SCENARIO])
        for row in skills["items"]:
            name = row["id"]
            self.assertEqual(row["scope"], "qa" if name in QA else "analysis")
            if name in QA:
                self.assertEqual(row["tools"], QA[name])
            self.assertFalse({"body", "keywords", "planning", "interpretation", "reference"} & row.keys())
            self.assertTrue(row["version"] and row["description"] and row["steps"])
            for field in ("inputs", "scenarios", "steps", "outputs", "focus", "examples"):
                self.assertTrue(row[field] and all(text.strip() for text in row[field]), (name, field))
        for tool in tools["items"]:
            linked = [s for s in skills["items"] if tool["name"] in s["tools"]]
            self.assertTrue(linked)
            self.assertEqual([s["id"] for s in linked], tool["skills"])
            self.assertTrue(all(s["scope"] == tool["scope"] for s in linked))
        payload = json.dumps(tools, ensure_ascii=False)
        for token in (FOREIGN, "服务端说明", "test-only", "127.0.0.1", "discovered", "allowlist"):
            self.assertNotIn(token, payload)

    def test_old_endpoints_and_analysis_validation_remain_separate(self):
        with patch.object(GatewayClient, "list_tools", return_value=[{"name": n} for n in self.raw["tools"]]):
            self.assertEqual([t["name"] for t in self.client.get(TOOLS).json()], list(TOOL_DETAILS))
        self.assertEqual([s["id"] for s in self.client.get(SKILLS).json()], list(NAMES))
        self.admin.assert_not_called()
        for url in (SKILLS, TOOLS):
            self.assertEqual(self.client.get(url + "?scope=other").status_code, 422)
        self.directory(SKILLS)
        self.assertEqual(list(skill_catalog.load_catalog()), list(NAMES))
        self.assertEqual(set(skill_catalog.load_catalog()["comprehensive"].includes), set(NAMES[1:]))

    def test_filtered_by_permission_connection_discovery_and_current_route(self):
        def names():
            return [item["name"] for item in self.directory(TOOLS)["items"]]
        for field in ("allowlist", "tools"):
            self.raw[field].remove(HISTORY)
            self.assertNotIn(HISTORY, names())
            self.raw[field].append(HISTORY)
        case = self.raw["services"]["case"]
        case["discovered"].pop(HISTORY)
        self.assertNotIn(HISTORY, names())
        self.assertIn(skill_catalog.CASE, names())
        case["discovered"][HISTORY] = ""
        for change in ({"enabled": False}, {"status": "unavailable"}):
            with patch.dict(case, change):
                self.assertEqual(set(names()), set(BUILTIN_TITLES) - {HISTORY, skill_catalog.CASE})
        self.assertEqual(set(names()), set(BUILTIN_TITLES))
        self.assertEqual(len(self.directory(SKILLS)["items"]), 9)

    def test_reload_updates_version_ignores_unknown_folders_and_isolates_a_bad_qa_file(self):
        shutil.copytree(self.root / "report_qa", self.root / "unregistered")
        path = self.root / "qa/historical_statistics/SKILL.md"
        initial = path.read_text(encoding="utf-8-sig")
        version = next(r["version"] for r in self.directory(SKILLS)["items"] if r["id"] == "historical_statistics")
        for broken in ("未公开路径与内部字段", initial.replace(HISTORY, SCENARIO), initial.replace(HISTORY, FOREIGN),
                       initial.replace("version: " + version, 'version: ""'),
                       initial.replace("version: " + version, "version: 1.invalid.0")):
            path.write_text(broken, encoding="utf8")
            data = self.directory(SKILLS)
            self.assertEqual([r["id"] for r in data["items"]], [*NAMES, "report_qa", "scenario_analysis"])
            self.assertEqual(len(data["warnings"]), 1)
            self.assertNotIn(broken, str(data))
            self.assertNotIn(str(self.root), str(data))
            tools = self.directory(TOOLS)
            self.assertEqual(next(t["skills"] for t in tools["items"] if t["name"] == HISTORY), [])
        path.write_text(initial.replace("version: " + version, "version: 10.3.5"), encoding="utf8")
        rows = self.directory(SKILLS)["items"]
        self.assertEqual(len(rows), 9)
        self.assertEqual(next(r["version"] for r in rows if r["id"] == "historical_statistics"), "10.3.5")

    def test_gateway_error_does_not_block_skills_or_expose_exception(self):
        self.admin.side_effect = httpx.ConnectError("私有诊断信息")
        r = self.client.get(TOOLS + "?scope=all")
        self.assertEqual(r.status_code, 503)
        self.assertNotIn("私有诊断信息", r.text)
        self.assertEqual(len(self.directory(SKILLS)["items"]), 9)

    def test_broken_analysis_catalog_cannot_expand_qa_permissions(self):
        (self.root / "analysis/report/SKILL.md").write_text("broken", encoding="utf8")
        self.assertEqual(self.client.get(SKILLS).status_code, 503)
        rows = self.directory(SKILLS)
        self.assertTrue(rows["warnings"])
        self.assertEqual([s["id"] for s in rows["items"]], list(QA))
        self.assertEqual(len(self.directory(TOOLS)["items"]), 6)
