"""新版全量评估、专业重点和配置边界。仅用受控响应，不向任何厂商发送请求。"""
import json
import os
from pathlib import Path
import shutil
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

from fastapi.testclient import TestClient

from riskapp.app import app
from riskapp.executor import ExecutionError, execute_task
from riskapp.market import save_snapshot
from riskapp.skill_catalog import DEFAULT_GOAL, ROOT, load_catalog, tool_directory, MARKET, RISK, CASE, REPORT
from riskapp.tracing import TraceStore
from tools.check_t06 import FixedGateway, fixed_planner, scenario


class ApiBoundaries(unittest.TestCase):
    def setUp(self):
        self.path = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, {"RISKAPP_DATA_DIR":str(self.path),
                                                  "RISK_DB_PATH":str(self.path/"tasks.sqlite3")}))
        self.client = self.enterContext(TestClient(app))

    def test_history_no_invented_effort_and_no_warmup_in_dates(self):
        store = self.client.app.state.traces
        store.start_task("old", {"mode":"surface", "as_of":"2022-06-06"}, "kimi")
        store.finish_task("old","completed",result={"model":"legacy-model"})
        old = self.client.get("/api/tasks").json()[0]
        self.assertEqual(old["result_model"],"legacy-model")
        self.assertNotIn("reasoning_effort",old["inputs"])
        before = store.get_task("old")
        doc={"source":"real", "as_of":"2021-12-31","underlying":"510050","rows":[{"iv":.21}],
             "provider":"test","units":{"iv":"decimal"},"quality":{"status":"test"}}
        ref=save_snapshot(doc)
        save_snapshot({**doc,"as_of":"2022-01-04"})
        self.assertEqual([r["as_of"] for r in self.client.get("/api/samples").json()],["2022-01-04"])
        with patch("riskapp.web_tasks.provider_status",return_value={"configured":True}):
            for extra in ({},{"model":"deepseek-v4-pro"},{"reasoning_effort":"none"},{"mode":"portfolio"}):
                body={"data_id":ref if not extra else self.client.get("/api/samples").json()[0]["data_id"],
                      "provider":"kimi", **extra}
                self.assertEqual(self.client.post("/api/tasks",json=body).status_code,422)
        self.assertEqual(store.get_task("old"),before)
        self.assertEqual(len(store.recent()),1)

    def test_public_catalog_and_cross_links(self):
        catalog=self.client.get("/api/skills").json()
        self.assertEqual([r["id"] for r in catalog],["comprehensive","surface","greeks","portfolio","case_review","report"])
        self.assertTrue(all(not (set(r) & {"body","reference","keywords"}) for r in catalog))
        full=tool_directory([{"name":n} for n in (REPORT,CASE,RISK,MARKET)])
        self.assertEqual(len(full),4)
        for tool in full:
            self.assertEqual(tool["skills"],[s["id"] for s in catalog if tool["name"] in s["tools"]])
        self.assertEqual(full[2]["skills"],["comprehensive","case_review"])
        self.assertEqual([r["name"] for r in tool_directory([{"name":MARKET}])],[MARKET])


class SkillBehavior(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.path=Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.store=TraceStore(self.path/"trace.sqlite3")
        self.root=self.path/"skills"
        shutil.copytree(ROOT,self.root)
        self.enterContext(patch("riskapp.executor.SKILLS",self.root))

    async def exercise(self,tid,goal="",decision="comprehensive",alert=False,mode="comprehensive"):
        calls=[]
        async def answer(stage,provider,**options):
            calls.append((stage,provider,options))
            self.assertEqual((options.pop("model"), options.pop("reasoning_effort")),("deepseek-flash","low"))
            if stage=="plan":
                return await fixed_planner()(provider,**options)
            text=json.dumps({"mode":decision}) if stage=="select" else "本次解读以有效观测为限。"
            return SimpleNamespace(text=text,total_tokens=3)
        features={key:{"value":.01,"level":0,"direction":"flat"} for key in
                  ("iv_deviation","rr25_change","term_spread","curvature","concentration")}
        if alert:
            features["concentration"]["level"]=3
        gateway=FixedGateway(3 if alert else 0,risk_override={
            "triggers":["concentration"] if alert else [],"features":features})
        task=await execute_task(trace_id=tid,as_of="2026-11-13",source="simulated",data_id="sample",
            provider="deepseek",goal=goal,mode=mode,model="deepseek-flash",reasoning_effort="low",
            store=self.store,gateway=gateway,planner=lambda p,**k:answer("plan",p,**k),
            narrator=lambda p,**k:answer("report",p,**k),selector=lambda p,**k:answer("select",p,**k))
        self.assertEqual(task["status"],"completed")
        self.assertEqual(len(task["result"]["risk"]["features"]),5)
        return task["result"],dict((stage,v) for stage,_,v in calls),[r["tool"] for r in gateway.calls]

    async def test_configuration_changes_real_load_and_references(self):
        first,calls,tools = await self.exercise("default"," \n ")
        self.assertEqual(first["skills"],["comprehensive","report"])
        self.assertNotIn("select",calls)
        self.assertEqual(calls["plan"]["goal"],DEFAULT_GOAL)
        self.assertNotIn("曲面指标口径",calls["plan"]["skills"])
        self.assertIn("单日风险报告",calls["plan"]["skills"])
        file=self.root/"comprehensive"/"SKILL.md"
        file.write_text(file.read_text(encoding="utf8").replace("defaults: [report]","defaults: [report, surface]"),encoding="utf8")
        second,changed,again=await self.exercise("config")
        self.assertEqual(second["skills"],["comprehensive","report","surface"])
        self.assertEqual([h["skill"] for h in second["highlights"]],["surface"])
        self.assertIn("曲面指标口径",changed["plan"]["skills"])
        self.assertEqual(first["risk"]["features"],second["risk"]["features"])
        self.assertEqual(tools,again)
        self.assertEqual(tools,[MARKET,RISK,REPORT])
        file.write_text(file.read_text(encoding="utf8").replace(MARKET,"unknown__tool"),encoding="utf8")
        with self.assertRaises(ExecutionError):
            await self.exercise("denied")
        self.assertEqual(self.store.get_task("denied")["status"],"failed")

    async def test_user_goal_and_unrelated_alert_merge_once(self):
        r,calls,tools=await self.exercise("combined","只看期限利差","surface",True)
        self.assertEqual(tools,[MARKET,RISK,CASE,REPORT])
        self.assertEqual(r["skills"],["comprehensive","report","surface","greeks","case_review"])
        self.assertIn("用户",r["skill_reasons"]["surface"])
        self.assertIn("单项异常",r["skill_reasons"]["greeks"])
        self.assertNotIn("标准合约截面集中度",calls["plan"]["skills"])
        self.assertIn("标准合约截面集中度",str(calls["report"]["evidence"]))
        self.assertEqual(r["risk"]["alert_level"],3)
        self.assertEqual(r["risk"]["triggers"],["concentration"])
        self.assertEqual([h["skill"] for h in r["highlights"]],["surface","greeks","case_review"])

    async def test_single_modes_and_combined_decision(self):
        for mode, text, expected in (("surface","曲面指标口径",[MARKET,RISK]),("portfolio","模拟组合与情景影响",[MARKET,RISK]),
                                    ("greeks","标准合约截面集中度",[MARKET,RISK]),
                                    ("case_review","相似风险事件的边界",[MARKET,RISK]),
                                    ("report","单日风险报告",[MARKET,RISK,REPORT])):
            r,calls,tools=await self.exercise(mode,mode=mode)
            self.assertEqual(r["skills"],[mode])
            self.assertIn(text,calls["plan"]["skills"])
            self.assertEqual(tools,expected)
            self.assertEqual([h["skill"] for h in r["highlights"]],[] if mode=="report" else [mode])
        both,_,_=await self.exercise("joint","偏斜与组合","both")
        self.assertEqual([h["skill"] for h in both["highlights"]],["surface","portfolio"])

    async def test_bad_semantic_choice_falls_back_to_metadata(self):
        row,_,_=await self.exercise("miss","解释一下组合敞口","outside")
        self.assertEqual(row["skills"],["comprehensive","report","portfolio"])
        self.assertTrue(any(e["status"]=="fallback" and e["event_type"]=="intent"
                            for e in self.store.events("miss")))

    async def test_optional_case_timeout_keeps_market_assessment(self):
        row = await scenario(self.store, "timeout-case",
                             gateway=FixedGateway(level=2, timeout_tool=CASE, timeout_count=2))
        self.assertEqual((row["status"], row["case"], row["level"]), ("partial", "unavailable", 2))
        self.assertEqual([v["tool"] for v in row["calls"]], [MARKET, RISK, CASE, CASE, REPORT])
        self.assertTrue(row["reported"])

    async def test_skill_metadata_and_reference_boundaries(self):
        file = self.root / "surface" / "SKILL.md"
        content = file.read_text(encoding="utf-8").replace("keywords: [", "keywords: [定制目标, ")
        content = content.replace("indicators: [", "indicators: [concentration, ")
        file.write_text(content.replace("focus: [", "focus: [定制说明, "), encoding="utf-8")
        row, calls, _ = await self.exercise("new_keyword", "定制目标", "outside")
        self.assertIn("surface", row["skills"])
        self.assertIn("定制说明", calls["plan"]["skills"])
        row, _, _ = await self.exercise("new_alarm", alert=True)
        self.assertIn("单项异常", row["skill_reasons"]["surface"])
        doc = next((self.root / "surface" / "references").glob("*.md"))
        doc.write_text("", encoding="utf-8")
        with self.assertRaisesRegex(ExecutionError, "参考资料为空"):
            await self.exercise("empty_ref", "定制目标", "outside")
        doc.unlink()
        with self.assertRaisesRegex(ExecutionError, "缺少参考资料"):
            await self.exercise("missing_ref", "定制目标", "outside")
