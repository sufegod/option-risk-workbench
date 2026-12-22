"""Q15。隔离正式任务和问答库，模型只返回受控数据，不请求线上服务。"""
import asyncio
import json
import os
import platform
import secrets
import sqlite3
import threading
from contextlib import closing, contextmanager
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
import yaml
from starlette.responses import Response

from riskapp.integrations.models import client as models
from riskapp.qa.calculations import scenario as qa_scenario
from riskapp.qa import orchestrator as report_qa
from riskapp.app import app
from riskapp.integrations.mcp.gateway import build_gateway
from riskapp.integrations.mcp.client import (
    BUILTIN_TITLES,
    SERVICE_NAMES,
    GatewayClient,
    TimeoutUpdate,
)
from riskapp.integrations.mcp.qa_tools import SCENARIO
from riskapp.qa.api import QARuntime, Question
from riskapp.integrations.mcp.services import build_service
from riskapp.agent.skill_loader import MARKET, REPORT, RISK
from riskapp.runtime.records.tracing import TraceStore
from tools.support.mcp_server import serve
from tools.support.qa_positions import fixture

CHOICE = {"provider": "kimi", "model": "q15-offline", "reasoning_effort": "medium"}
TASK = {**CHOICE, "workbench": {"market": "simulated", "scenario": "S02", "strength": "medium", "portfolio": "P02"}}
QUESTION = "对比S02轻度、中度和重度三种情景，市场预警等级和组合模拟损益分别是多少？"
PLAN = {"operations": ["scenario"], "scenario": {"dimension": "strength", "requested_count": 3,
        "explicit_levels": ["light", "medium", "strong"], "explicit_scenarios": ["S02"],
        "portfolio_mode": "unspecified"}}


def save_evidence(name, evidence):
    if path := os.getenv("Q15_EVIDENCE_DIR"):
        out = Path(path)
        out.mkdir(exist_ok=True, parents=True)
        with (out / (name + ".json")).open("x", encoding="utf8") as stream:
            json.dump(evidence, stream, ensure_ascii=False, indent=2)


def model_reply(obj, *, total=17):
    return models.ModelReply(**CHOICE, actual_model="q15-offline-v1", actual_effort="medium",
                             text=json.dumps(obj, ensure_ascii=False), latency_ms=23, input_tokens=11,
                             output_tokens=6, reasoning_tokens=2, total_tokens=total)


class ModelTimeoutTests(IsolatedAsyncioTestCase):
    async def run_failed(self, question, replies):
        root = Path(self.enterContext(TemporaryDirectory()))
        qa = QARuntime(root / "qa.sqlite3")
        trace, key = "web-" + uuid4().hex, str(uuid4())
        body = Question(request_id=key, question=question)
        self.assertTrue(qa.store.begin(trace, key, question))
        qa.running[trace] = key
        with (patch.object(report_qa, "_report", return_value=fixture() | {"model": CHOICE["model"]}),
              patch.object(report_qa, "_binding", return_value=(CHOICE, "q15-offline-v1")),
              patch.object(models, "_complete", side_effect=replies) as complete):
            await qa.run({"trace_id": trace}, body, [])
        self.assertEqual(complete.await_count, len(replies))
        row, = qa.store.rows(trace)
        self.assertEqual(row["status"], "failed")
        self.assertEqual(row["model"], CHOICE["model"])
        self.assertEqual([c["stage"] for c in row["usage"]["calls"]],
                         ["plan" if c.kwargs["planning"] else "explain" for c in complete.await_args_list])
        save_evidence(self._testMethodName, {"任务": trace, "受控离线请求数": complete.await_count, "记录": row})
        return row

    async def run_timeout(self, question, replies):
        row = await self.run_failed(question, replies)
        self.assertIn("未改用其他模型", row["detail"])
        usage = row["usage"]
        failed = usage["calls"][-1]
        self.assertEqual(failed["status"], "timeout")
        self.assertGreaterEqual(failed["latency_ms"], 0)
        for k in ("total_tokens", "input_tokens", "output_tokens", "reasoning_tokens"):
            self.assertIsNone(failed[k])
            self.assertIsNone(usage[k])
        return row

    async def test_rejected_text_keeps_call_without_saving_unsafe_content(self):
        row = await self.run_failed("本次报告使用什么模型？", [model_reply("已经修改持仓。")])
        self.assertIn("已阻止展示", row["detail"])
        self.assertNotIn("已经修改持仓", str(row))
        self.assertEqual(row["usage"]["calls"][0]["status"], "ok")
        self.assertEqual(row["usage"]["total_tokens"], 17)
        self.assertEqual(row["usage"]["latency_ms"], 23)

    async def test_explain_timeout_preserves_plan_without_overstating_total(self):
        row = await self.run_timeout("全仓净 Vega 合计多少？", [
            model_reply({"operations": ["local"]}), models.ModelAccessError("离线 API 请求超时。")])
        self.assertIn("31,400", row["answer"])
        self.assertEqual(row["usage"]["calls"][0]["total_tokens"], 17)

    async def test_plain_question_timeout(self):
        await self.run_timeout("本次报告使用什么模型？", [TimeoutError()])

    async def test_plan_timeout(self):
        await self.run_timeout("全仓净 Vega 合计多少？", [TimeoutError()])


def question(text=QUESTION):
    return {"request_id": str(uuid4()), "question": text}


@contextmanager
def hold_calculation():
    """Risk 已开始试算并持有问答名额。延迟计算返回，正式评估仍走同一服务。"""
    started, release, returned = threading.Event(), threading.Event(), threading.Event()
    original = qa_scenario._simulated

    def slow(*args):
        started.set()
        if not release.wait(85):
            raise TimeoutError
        try:
            return original(*args)
        finally:
            returned.set()

    with patch.object(qa_scenario, "_simulated", side_effect=slow) as call:
        try:
            yield started, returned, call
        finally:
            release.set()


class SharedRiskTests(IsolatedAsyncioTestCase):
    """四项内置服务、网关和网页走独立的环回 HTTP 端口。全程仅用新生成的模拟数据。"""

    async def asyncSetUp(self):
        asyncio.get_running_loop().slow_callback_duration = 2
        self.root = Path(self.enterContext(TemporaryDirectory()))
        key, inner = secrets.token_hex(24), secrets.token_hex(24)
        self.enterContext(patch.dict(os.environ, RISKAPP_DATA_DIR=str(self.root),
                                     RISK_DB_PATH=str(self.root / "tasks.sqlite3"),
                                     RISK_SERVICE_KEY=inner, GATEWAY_API_KEY=key))
        for name in ("riskapp.runtime.workbench.tasks.provider_status", "riskapp.integrations.models.client.provider_status"):
            self.enterContext(patch(name, return_value={"configured": True}))
        self.enterContext(patch.object(models, "_selection", return_value=(SimpleNamespace(checks={}), CHOICE)))
        self.enterContext(patch.object(models, "selection_names", return_value={
            "provider_name": "离线测试", "model_name": CHOICE["model"]}))
        self.enterContext(patch("riskapp.integrations.models.storage.remember"))
        self.calls = []
        self.enterContext(patch.object(models, "_complete", side_effect=self.offline_model))
        self.services = {name: build_service(name) for name in SERVICE_NAMES}
        services = {k: {"url": await self.enterAsyncContext(serve(v)), "timeout": 80}
                    for k, v in self.services.items()}
        config = self.root / "gateway.yaml"
        config.write_text(yaml.safe_dump({"services": services, "allowlist": list(BUILTIN_TITLES)}), encoding="utf8")
        gateway = build_gateway(config, key, TraceStore(), inner)
        os.environ["GATEWAY_URL"] = await self.enterAsyncContext(serve(gateway))
        self.base = (await self.enterAsyncContext(serve(app))).removesuffix("/mcp")
        self.http = await self.connect()
        self.qa, self.traces = app.state.report_qa, app.state.traces
        self.proof = {"版本": app.version, "环境": [platform.platform(), platform.python_version()],
                      "模型": "受控离线返回，耗时字段与用量字段为测试输入", "输入": TASK, "任务": [],
                      "问答受控模型请求": self.calls}
        self.trace, self.headers = await self.formal_task()
        self.url = "/api/report-qa/" + self.trace
        self.before = self.fingerprint()

    async def connect(self):
        return await self.enterAsyncContext(httpx.AsyncClient(base_url=self.base, trust_env=False, timeout=90))

    async def offline_model(self, provider, instructions, payload, *, planning, **kwargs):
        if "目录" in payload:
            return model_reply({"steps": [{"tool": name, "arguments": {"mode": "comprehensive"} if name == RISK else {},
                                           "run_if": "always"} for name in payload["必要工具"]]})
        if "问题" not in payload:
            return model_reply({"summary": "", "market": "", "portfolio": ""})
        self.calls.append({"阶段": "plan" if planning else "explain", "问题": payload["问题"],
                           "引用": payload.get("引用"), "前文": payload.get("相关前文（从旧到新）", [])})
        if planning:
            return model_reply(PLAN)
        return model_reply([{"id": "scenario", "dir": "未知", "t": payload["本轮证据"][0]}], total=None)

    async def submit(self):
        return await self.http.post("/api/tasks", json=TASK, headers={"X-Report-QA": "start"})

    async def formal_task(self):
        response = await self.submit()
        self.assertEqual(response.status_code, 202, response.text)
        trace = response.json()["trace_id"]
        async with asyncio.timeout(65):
            while self.traces.status(trace) in {"queued", "running"}:
                await asyncio.sleep(.05)
        task = self.traces.get_task(trace)
        self.assertEqual(task["status"], "completed", task["result"].get("error"))
        events = self.traces.events(trace)
        tools = [e["tool"] for e in events if e["event_type"] == "tool" and e["status"] == "ok"]
        self.assertEqual(tools, [MARKET, RISK, REPORT])
        self.proof["任务"].append({"编号": trace, "快照": task["inputs"]["data_id"], "工具": tools,
                                  "规则": task["result"]["rule_version"], "状态": task["status"],
                                  "创建": task["created_at"], "更新": task["updated_at"], "耗时ms": task["elapsed_ms"]})
        return trace, {"X-Report-QA": "local", "X-QA-Session": response.json()["qa_session"]}

    def fingerprint(self):
        with self.traces.connect() as db:
            tasks = db.execute("SELECT * FROM tasks ORDER BY trace_id").fetchall()
            events = db.execute("SELECT * FROM trace_events ORDER BY event_id").fetchall()
        rows = [tuple(row) for row in tasks + events]
        state = {"任务数": len(tasks), "事件数": len(events), "行摘要": sha256(repr(rows).encode()).hexdigest()}
        for name in ("market", "assessments", "reports"):
            files = sorted((self.root / name).rglob("*.*"))
            digest = sha256()
            for path in files:
                digest.update(path.relative_to(self.root).as_posix().encode())
                digest.update(str(path.stat().st_mtime_ns).encode())
                digest.update(path.read_bytes())
            state[name] = [len(files), digest.hexdigest()]
        return state

    def audit(self):
        path = self.root / "qa_audit.sqlite3"
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            return [dict(row) for row in db.execute("""SELECT created_at,trace_id,request_id,data_id,tool,
                status,elapsed_ms FROM qa_tool_events ORDER BY event_id""")]

    async def ask(self, data, expected=200):
        result = await self.http.post(self.url + "/ask", headers=self.headers, json=data)
        self.assertEqual(result.status_code, expected, result.text)
        return result.json()

    async def control(self, action):
        response = await self.http.post(self.url + "/" + action, headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def finish(self, *states):
        audit, after = self.audit(), self.fingerprint()
        self.assertEqual([e["status"] for e in audit], list(states))
        self.assertTrue(all(e["tool"] == SCENARIO and e["elapsed_ms"] >= 0 for e in audit))
        self.assertEqual(self.before, after)
        self.proof.update(独立审计=audit, 正式任务与文件前=self.before, 正式任务与文件后=after)
        save_evidence(self._testMethodName, self.proof)

    async def test_concurrent_formal_disconnect_reconnect_and_switch(self):
        data = question()
        old = (self.traces.get_task(self.trace), self.traces.events(self.trace))
        with hold_calculation() as (started, _, call):
            request = asyncio.create_task(self.ask(data))
            self.assertTrue(await asyncio.to_thread(started.wait, 15))
            duplicate = await self.ask(data)
            self.assertTrue(duplicate["busy"])
            self.assertEqual(len(duplicate["rows"]), 1)
            self.assertIn("等待", (await self.ask(question(), 409))["detail"])
            request.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await request
            await self.http.aclose()
            self.http = await self.connect()
            progress = await self.http.get(self.url + "/progress", params={"request_id": data["request_id"]},
                                           headers=self.headers)
            self.assertIn("正在核算情景试算", progress.text)
            self.assertEqual(await self.ask(data), duplicate)
            trace, headers = await self.formal_task()
            self.assertNotEqual(trace, self.trace)
            self.assertEqual(self.proof["任务"][0]["快照"], self.proof["任务"][1]["快照"])
            self.assertEqual([e["status"] for e in self.audit()], ["running"])
            self.assertEqual(old, (self.traces.get_task(self.trace), self.traces.events(self.trace)))
            self.before = self.fingerprint()
            self.assertEqual(self.before["任务数"], 2)
            self.assertFalse((await self.control("end"))["active"])
            await self.ask(data, 403)
            next_url = "/api/report-qa/" + trace
            self.assertFalse((await self.http.get(next_url, headers=headers)).json()["rows"])
            new = question("请保存我的持仓")
            answer = (await self.http.post(next_url + "/ask", headers=headers, json=new)).json()["rows"]
            self.assertIn("只读", answer[0]["answer"])
            self.assertEqual(call.call_count, 1)
            self.proof.update(双击和重连=duplicate, 已断开客户端=True, 进度=progress.json(), 并行正式分析完成时=self.audit(),
                              新任务回答=answer)
        async with asyncio.timeout(30):
            while self.trace in self.qa.running or self.qa.lock.locked():
                await asyncio.sleep(.05)
        row, = self.qa.store.rows(self.trace)
        self.assertEqual(row["status"], "answered", row["detail"])
        self.assertEqual(row["request_id"], data["request_id"])
        usage = row["usage"]
        self.assertEqual([c["stage"] for c in usage["calls"]], ["plan", "explain"])
        self.assertEqual([c["阶段"] for c in self.calls], ["plan", "explain"])
        self.assertEqual([c["total_tokens"] for c in usage["calls"]], [17, None])
        self.assertIsNone(usage["total_tokens"])
        self.assertEqual((usage["input_tokens"], usage["output_tokens"], usage["reasoning_tokens"]), (22, 12, 4))
        self.assertGreaterEqual(row["elapsed_ms"], usage["events"][0]["elapsed_ms"])
        self.assertEqual(usage["display"][0]["charts"][0]["values"], [1, 2, 3])
        self.assertEqual((await self.http.get(next_url, headers=headers)).json()["rows"], answer)
        self.proof["原任务迟到回复"] = row
        self.finish("ok")

    @contextmanager
    def deny_answer_write(self):
        """仅在隔离问答库拒绝结果更新，保留读取、删除和审计功能。"""
        def execute(sql):
            with closing(sqlite3.connect(self.qa.store.path)) as db, db:
                db.execute(sql)

        execute("""CREATE TRIGGER fail_finish BEFORE UPDATE ON qa_messages
                   BEGIN SELECT RAISE(ABORT, 'Q15'); END""")
        try:
            yield
        finally:
            execute("DROP TRIGGER fail_finish")

    async def test_clear_during_tool_before_and_after_recovery(self):
        first, second, third = question(), question(), question()
        with hold_calculation() as (started, _, _):
            pending = asyncio.create_task(self.ask(first))
            self.assertTrue(await asyncio.to_thread(started.wait, 15))
            self.assertFalse((await self.control("clear"))["rows"])
            self.assertIn("清理", (await self.ask(first, 409))["detail"])
            replacement = await self.ask(question("请修改持仓并保存"))
            self.assertIn("只读", replacement["rows"][0]["answer"])
        self.assertEqual((await pending)["rows"], replacement["rows"])
        self.assertEqual([c["阶段"] for c in self.calls], ["plan"])
        self.proof["计算中清理后迟到"] = {"已清理": first["request_id"], "仅剩": replacement["rows"]}
        await self.control("clear")

        with hold_calculation() as (started, _, _):
            pending = asyncio.create_task(self.ask(second))
            self.assertTrue(await asyncio.to_thread(started.wait, 15))
            self.assertEqual(self.qa.store.rows(self.trace)[0]["status"], "pending")
        with self.deny_answer_write():
            failed = await pending
            self.assertTrue(failed["unsaved"])
            self.assertEqual(failed["rows"][0]["status"], "unsaved")
            await self.ask(question(), 409)
            self.assertEqual((await self.http.post(self.url + "/recover", headers=self.headers)).status_code, 503)
            self.assertEqual(self.qa.store.rows(self.trace)[0]["status"], "pending")
        original = failed["rows"][0]
        self.assertFalse((await self.control("clear"))["rows"])
        self.assertFalse((await self.control("recover"))["rows"])
        self.assertFalse(self.qa.store.finish(self.trace, second["request_id"], answer=original["answer"]))
        await self.ask(second, 409)
        self.assertEqual(len(self.calls), 3)
        self.proof["补存前清理"] = {"未保存": original["request_id"], "补存后记录": self.qa.store.rows(self.trace)}

        with self.deny_answer_write():
            failed = await self.ask(third)
            self.assertTrue(failed["unsaved"])
        answer = failed["rows"][0]
        self.assertTrue(answer["answer"] and answer["display"])
        recovered = await self.control("recover")
        self.assertEqual(recovered["rows"], [answer | {"status": "answered"}])
        self.assertEqual(await self.control("recover"), recovered)
        self.assertEqual(await self.ask(third), recovered)
        self.assertEqual(len(self.calls), 5)
        self.assertFalse((await self.control("clear"))["rows"])
        self.assertFalse((await self.control("recover"))["rows"])
        await self.ask(third, 409)
        self.assertFalse(self.qa.store.rows(self.trace))
        self.assertEqual(len(self.calls), 5)
        self.proof["补存后清理"] = {"原答案": answer, "补存": recovered, "清理后记录": self.qa.store.rows(self.trace)}
        self.finish("ok", "ok", "ok")

    async def test_timeout_late_return_and_shared_service_outage(self):
        gateway = GatewayClient()
        state = await gateway.status()
        limits = dict.fromkeys(SERVICE_NAMES, 40) | {"risk": 3}
        await gateway.configure(TimeoutUpdate(revision=state["revision"], timeouts=limits))
        data = question()
        with hold_calculation() as (started, returned, call):
            timeout = await self.ask(data)
            self.assertTrue(started.is_set())
            self.assertFalse(returned.is_set())
            timed_out, = timeout["rows"]
            self.assertEqual(timed_out["status"], "failed")
            self.assertIn("超时", timed_out["detail"])
            self.assertEqual(self.audit()[0]["status"], "timeout")
            self.assertEqual(await self.ask(data), timeout)
            self.assertEqual(call.call_count, 1)
        self.assertTrue(await asyncio.to_thread(returned.wait, 30))
        self.assertEqual(await self.control("recover"), timeout)
        self.assertEqual(await self.ask(data), timeout)
        self.assertEqual([c["阶段"] for c in self.calls], ["plan"])
        row, = self.qa.store.rows(self.trace)
        self.assertEqual(row["usage"]["events"][0]["status"], "timeout")
        self.assertFalse(row["usage"]["display"])
        self.proof["工具超时并迟到"] = row

        with patch.object(self.services["risk"], "app", Response(status_code=503)):
            offline = await gateway.check("risk")
            self.assertEqual(offline["services"]["risk"]["status"], "unavailable")
            unavailable = await self.ask(question())
            self.assertIn("暂不可用", unavailable["rows"][-1]["detail"])
            blocked = await self.submit()
            self.assertEqual(blocked.status_code, 503)
            self.assertIn(RISK, blocked.text)
            self.assertEqual(len(self.calls), 2)
            self.proof["共享Risk服务故障"] = {"问答": unavailable["rows"][-1], "正式分析": blocked.json(),
                                              "正式分析HTTP": blocked.status_code}
        self.assertEqual((await gateway.check("risk"))["services"]["risk"]["status"], "online")
        self.assertEqual([c["阶段"] for c in self.calls], ["plan", "plan"])
        self.finish("timeout", "unavailable")
