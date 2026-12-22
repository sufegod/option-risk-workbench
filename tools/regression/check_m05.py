"""M05 通过 HTTP 传输层检查三阶段请求。--live 另用配置凭证对五款模型各做一次简短意图识别。"""
import argparse
import asyncio
import hashlib
import json
import logging
import sys
from pathlib import Path
from unittest.mock import patch

import httpx

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from riskapp.integrations.models import client as models


TARGETS = {
    "deepseek": ("deepseek-flash", "deepseek-v4-pro"),
    "kimi": ("kimi-k3.1-pro", "kimi-k3.1-pro-highspeed", "kimi-k3"),
}
CHOICES = {"surface": "波动率曲面", "portfolio": "模拟持仓", "comprehensive": "综合分析"}
TOOL = "market__get_iv_surface"
PLAN = {"steps": [{"tool": TOOL, "arguments": {}, "run_if": "always"}]}
GOAL = "模拟练习，只解释波动率曲面。"
CATALOG = [{"name": TOOL, "inputSchema": {"type": "object", "additionalProperties": False}}]


async def check_outbound():
    """替换底层网络传输，保留真实 Agents、OpenAI SDK 和 HTTP 载荷序列化。"""
    rows, requests = [], []
    reply = ""

    async def intercept(transport, request):
        body = json.loads(request.content)
        assert "thinking" not in body
        requests.append({"url": str(request.url), "model": body["model"],
                         "effort": body["reasoning_effort"], "format": body.get("response_format")})
        return httpx.Response(200, json={
            "id": "m05", "model": "test-" + body["model"], "object": "chat.completion", "created": 1,
            "choices": [{"index": 0, "message": {"role":"assistant", "content": reply}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 6, "completion_tokens": 4, "total_tokens": 10,
                      "completion_tokens_details": {"reasoning_tokens": 2}},
        })

    with patch.object(models, "_key", return_value="fixture"), \
            patch.object(httpx.AsyncHTTPTransport, "handle_async_request", intercept):
        for provider, names in TARGETS.items():
            efforts = ["low", "high", "max"]
            if provider == "deepseek":
                efforts.insert(0,"none")
            endpoint = models.PROVIDERS[provider][0] + "/chat/completions"
            for name in names:
                for effort in efforts:
                    requests.clear()
                    params = {"provider":provider, "model": name, "reasoning_effort": effort}
                    reply = '{"mode":"surface"}'
                    select = await models.select_mode(**params, goal=GOAL, descriptions=CHOICES)
                    reply = json.dumps(PLAN)
                    plan = await models.generate_plan(**params, goal=GOAL, catalog=CATALOG, required_tools=[TOOL])
                    reply = "本例数据不足。"
                    report = await models.generate_report_text(**params, evidence={"scenario":"missing"})
                    assert len(requests) == 3
                    for i, result in enumerate((select, plan, report)):
                        assert requests[i] == {"url":endpoint, "model":name, "effort":effort,
                                               "format":{"type":"json_object"} if i < 2 else None}, requests[i]
                        assert result.model == name and result.reasoning_effort == effort
                        assert result.actual_model == "test-"+name
                        assert result.total_tokens == 10 and result.reasoning_tokens == 2
                    rows.append({**params, "verified_payloads":len(requests)})
    assert len(rows) == 17
    return rows


async def check_live(provider, name):
    # 仅发送固定模拟文本及三条技能名，默认档位。严禁把凭证、原响应或内部推理写入证据。
    params = models.resolve_selection(provider, name)
    try:
        reply = await models.select_mode(**params, goal=GOAL, descriptions=CHOICES)
        result = reply.model_dump(exclude={"text"})
        try:
            match = json.loads(reply.text).get("mode") == "surface"
        except (ValueError, AttributeError):
            match = False
        return {**result, "ok": match}
    except models.ModelAccessError as exc:
        return {**params, "ok":False, "error":str(exc)}
    except Exception as exc:
        return {**params, "ok":False, "error":type(exc).__name__}


async def run(path, live):
    path.parent.mkdir(parents=True,exist_ok=True)
    if path.exists():
        raise FileExistsError("证据文件已存在，请指定新版本。")
    data = {"sha256":{p:hashlib.sha256((ROOT / p).read_bytes()).hexdigest() for p in
                      ("config/models.yaml", "riskapp/integrations/models/client.py", "tools/regression/check_m05.py")},
            "configured": models.provider_catalog(), "fixture": await check_outbound()}
    if live:
        # 只做可用性检查。厂商内顺序发送，避免给用户账户制造瞬时峰值。
        async def probe(provider):
            return [await check_live(provider, name) for name in TARGETS[provider]]

        replies = await asyncio.gather(*(probe(p) for p in TARGETS))
        data["live"] = [row for group in replies for row in group]
    with path.open("x",encoding="utf-8") as file:
        json.dump(data,file,ensure_ascii=False,indent=2)
    print("17 组原生档位的 51 个受控出站请求核对通过。证据文件", path)
    if live:
        print(json.dumps(data["live"], ensure_ascii=False, indent=2))
        if any(not row["ok"] for row in data["live"]):
            raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("path",type=Path)
    parser.add_argument("--live", action="store_true")
    args = parser.parse_args()
    logging.disable(logging.CRITICAL)
    asyncio.run(run(args.path, args.live))
