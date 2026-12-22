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
from riskapp.agent.executor import ExecutionError, execute_task
from riskapp.market.snapshots import save_snapshot
from riskapp.agent.skill_loader import DEFAULT_GOAL, ROOT, load_catalog, tool_directory, MARKET, RISK, CASE, REPORT
from riskapp.runtime.records.tracing import TraceStore
from tools.support.agent_fakes import FixedGateway, fixed_planner, scenario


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
        with patch("riskapp.runtime.workbench.tasks.provider_status",return_value={"configured":True}):
            for extra in ({},{"model":"deepseek-v4-pro"},{"reasoning_effort":"none"},{"mode":"portfolio"}):
                body={"data_id":ref if not extra else self.client.get("/api/samples").json()[0]["data_id"],
                      "provider":"kimi", **extra}
                self.assertEqual(self.client.post("/api/tasks",json=body).status_code,422)
        self.assertEqual(store.get_task("old"),before)
        self.assertEqual(len(store.recent()),1)

    def test_public_catalog_and_cross_links(self):
        catalog=self.client.get("/api/skills").json()
        self.assertEqual([r["id"] for r in catalog],["comprehensive","surface","greeks","portfolio","case_review","report"])
        self.assertTrue(all(not (set(r) & {"body","reference","keywords","planning","interpretation"}) for r in catalog))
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
        self.enterContext(patch("riskapp.agent.executor.SKILLS",self.root))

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

    async def test_configuration_changes_selected_knowledge_only(self):
        first,calls,tools = await self.exercise("default"," \n ")
        self.assertEqual(first["skills"],["comprehensive","report"])
        self.assertNotIn("select",calls)
        self.assertEqual(calls["plan"]["goal"],DEFAULT_GOAL)
        self.assertNotIn("曲面指标口径",str(calls))
        self.assertIn("风险报告生成",calls["plan"]["skills"])
        self.assertIn("单日风险报告",str(calls["report"]["evidence"]))
        file=self.root/"analysis"/"comprehensive"/"SKILL.md"
        file.write_text(file.read_text(encoding="utf8").replace("defaults: [report]","defaults: [report, surface]"),encoding="utf8")
        second,changed,again=await self.exercise("config")
        self.assertEqual(second["skills"],["comprehensive","report","surface"])
        self.assertEqual([h["skill"] for h in second["highlights"]],["surface"])
        self.assertIn("波动率曲面分析",changed["plan"]["skills"])
        self.assertNotIn("曲面指标口径",changed["plan"]["skills"])
        self.assertEqual(str(changed["report"]["evidence"]).count("曲面指标口径"),1)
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
        for marker in ("综合结论的优先次序","单日风险报告","曲面指标口径","标准合约截面集中度","相似风险事件的边界"):
            self.assertEqual(str(calls["report"]["evidence"]).count(marker),1)
        self.assertNotIn("模拟组合与情景影响",str(calls["report"]["evidence"]))
        self.assertEqual(r["risk"]["alert_level"],3)
        self.assertEqual(r["risk"]["triggers"],["concentration"])
        self.assertEqual([h["skill"] for h in r["highlights"]],["surface","greeks","case_review"])

    async def test_single_modes_and_combined_decision(self):
        for mode, text, expected in (("surface","波动率曲面分析",[MARKET,RISK]),("portfolio","持仓风险与情景分析",[MARKET,RISK]),
                                    ("greeks","Greeks 截面集中度分析",[MARKET,RISK]),
                                    ("case_review","历史风险案例回溯",[MARKET,RISK]),
                                    ("report","风险报告生成",[MARKET,RISK,REPORT])):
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

    async def test_skill_metadata_and_section_boundaries(self):
        file = self.root / "analysis" / "surface" / "SKILL.md"
        content = file.read_text(encoding="utf-8").replace("keywords: [", "keywords: [定制目标, ")
        content = content.replace("indicators: [", "indicators: [concentration, ")
        file.write_text(content.replace("focus: [", "focus: [定制说明, "), encoding="utf-8")
        row, calls, _ = await self.exercise("new_keyword", "定制目标", "outside")
        self.assertIn("surface", row["skills"])
        self.assertIn("定制说明", calls["plan"]["skills"])
        row, _, _ = await self.exercise("new_alarm", alert=True)
        self.assertIn("单项异常", row["skill_reasons"]["surface"])
        prefix, knowledge = content.split("## 专业解读")
        for bad in (prefix, prefix+"## 专业解读\n\n### 空节\n",
                    content.replace("## 调用规划", "## 其他"),
                    content.replace("## 专业解读","## 专业解读\n重复\n## 专业解读"),
                    content.replace("name: surface","name: surface\nreference: legacy.md"),
                    content.replace("name: surface","name: surface\nplanning: 未核对")):
            with self.subTest(suffix=bad[-30:]):
                file.write_text(bad, encoding="utf-8")
                with self.assertRaisesRegex(ValueError,"技能配置无法读取"):
                    load_catalog(self.root)
        probe = content.replace("## 参考附录", "仅用于受控验证的曲面解释。\n\n## 参考附录")
        file.write_text(probe + "\n附录示例污染探针 98157.45。", encoding="utf-8")
        _, changed, _ = await self.exercise("changed_explanation", "定制目标", "outside")
        self.assertNotIn("受控验证", changed["plan"]["skills"])
        self.assertEqual(str(changed["report"]["evidence"]).count("仅用于受控验证的曲面解释"),1)
        self.assertNotIn("98157.45", str(changed))
        self.assertNotIn("附录示例污染探针", str(load_catalog(self.root)["surface"].public()))

    def test_invalid_layout_and_version_rejected(self):
        file = self.root / "analysis" / "surface" / "SKILL.md"
        content = file.read_text(encoding="utf-8")
        line = next(s for s in content.splitlines() if s.startswith("version:"))
        for wrong in ("", 'version: "v1"', 'version: "01.0.0"', "version: 1", line + "\n" + line):
            with self.subTest(version=wrong), self.assertRaises(ValueError):
                file.write_text(content.replace(line, wrong), encoding="utf-8")
                load_catalog(self.root)
        for marker in ("## 参考附录", "### B 完整业务分析示例", "### 01 角色定位与业务目标",
                       "### 08 输出规范与质量检查"):
            for replacement in ("", marker + "\n重复\n" + marker):
                with self.subTest(marker=marker, replacement=replacement), self.assertRaises(ValueError):
                    file.write_text(content.replace(marker, replacement), encoding="utf-8")
                    load_catalog(self.root)
        first, rest = content.split("### 02 适用场景与职责边界")
        empty = first.split("### 01")[0] + "### 01 角色定位与业务目标\n\n### 02 适用场景与职责边界" + rest
        file.write_text(empty, encoding="utf-8")
        with self.assertRaises(ValueError):
            load_catalog(self.root)

    def test_all_appendices_excluded_and_example_only_supported(self):
        for file in self.root.glob("*/*/SKILL.md"):
            source = file.read_text(encoding="utf-8").split("## 参考附录")[0]
            file.write_text(source + "## 参考附录\n### B 完整业务分析示例\n仅限人读 72681.3。", encoding="utf-8")
        for name, skill in load_catalog(self.root).items():
            with self.subTest(name=name):
                self.assertEqual(skill.public()["version"], skill.version)
                self.assertNotIn("72681.3", skill.model_dump_json() + skill.prompt() + skill.explanation())
                self.assertNotIn("### 05", skill.prompt())
                self.assertNotIn("### 01", skill.explanation())

    def test_six_single_files_and_role_specific_prompts(self):
        specs = load_catalog(self.root)
        markers = {
            "comprehensive": ("综合结论的优先次序", "500 个交易日", "并列", "不可评"),
            "surface": ("曲面指标口径", "1.4826×MAD", "60 个交易日", "40 个有效", "认购端变化减认沽端变化", "相邻两点"),
            "greeks": ("标准合约截面集中度", "九区", "0.97", "1.03", "保留到期日", "绝对 Gamma"),
            "portfolio": ("模拟组合与情景影响", "对应 IV 步长", "80%", "100%", "零张", "不折算人民币"),
            "case_review": ("相似风险事件的边界", "连续交易日", "最多三例", "未发现同向事件", "不混入"),
            "report": ("单日风险报告", "市场风险分析", "历史案例对照", "持仓风险分析", "规则版本", "JSON 和 Markdown"),
        }
        self.assertEqual(set(specs), set(markers))
        with patch.object(Path, "read_text", side_effect=AssertionError("组装提示时不应重读文件")):
            for name, skill in specs.items():
                with self.subTest(name=name):
                    self.assertEqual([p.name for p in (self.root/"analysis"/name).rglob("*") if p.is_file()], ["SKILL.md"])
                    for marker in markers[name]:
                        self.assertIn(marker, skill.explanation())
                    self.assertNotIn(markers[name][0],skill.prompt(self.root))
                    self.assertNotIn(skill.planning,skill.explanation())
                    self.assertEqual(skill.explanation().count(skill.interpretation),1)
                    for other in markers.keys() - {name}:
                        self.assertNotIn(markers[other][0],skill.explanation())
