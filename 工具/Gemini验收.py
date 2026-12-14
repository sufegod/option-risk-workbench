"""用 Gemini 4 Neon XHigh 审阅 UTF-8 材料，将本轮原评语保存为新的 JSON 回执。"""

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path


MODEL = "gemini-4-neon-xhigh"
SETTINGS = {
    "toolPermission": "strict",
    "allowNonWorkspaceAccess": False,
    "permissions": {"deny": ["read_file(*)", "write_file(*)", "command(*)",
                             "read_url(*)", "execute_url(*)", "mcp(*)"]},
}


def find_cli():
    for candidate in (Path(os.environ.get("LOCALAPPDATA", "")) / "agy/bin/agy.exe",
                      shutil.which("agy")):
        if candidate and Path(candidate).is_file():
            return str(Path(candidate).resolve())
    raise FileNotFoundError("找不到 Antigravity CLI（agy）。")


def review(material):
    prompt = ("你是本项目的独立审查员。按下列送审文本中的任务要求作答。"
              "只依据随附材料和证据；证据不足时指出缺口。仅返回中文文字，"
              "不要访问文件、网络或工具，也不要输出凭证或密钥。\n\n" + material)
    event = {"event": "user", "message": {"content": prompt}}
    request = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
    command = [find_cli(), "--model", MODEL, "--settings", json.dumps(SETTINGS),
               "--disable-slash-commands", "--input-format", "stream-json",
               "--output-format", "stream-json", "--print-timeout", "15m"]
    with tempfile.TemporaryDirectory(prefix="gemini-review-") as isolated:
        process = subprocess.run(command, cwd=isolated, input=request,
                                 capture_output=True, timeout=930)
    if process.returncode:
        diagnostic = (process.stderr + process.stdout).lower()
        cause = "请核对登录、网络和模型可用性。"
        for key, message in [(b"authentication required", "请在官方 CLI 完成登录。"),
                             (b"quota", "请用 agy usage 核对当前额度。"),
                             (b"unknown model", "请用 agy models 核对模型清单。")]:
            if key in diagnostic:
                cause = message
                break
        raise ValueError(f"Antigravity CLI 退出码 {process.returncode}。{cause}")

    reported_model = None
    results = []
    for line in process.stdout.decode("utf-8-sig").splitlines():
        if not line.strip():
            continue
        entry = json.loads(line)
        if entry["event"] == "init":
            reported_model = entry["init"].get("model")
        elif entry["event"] == "result":
            results.append(entry["result"])
    if reported_model != MODEL:
        raise ValueError("CLI 初始化记录未确认指定的 Gemini 4 Neon XHigh 模型。")
    if len(results) != 1 or results[0].get("status") != "SUCCESS":
        raise ValueError("CLI 未返回本轮唯一的成功结果。")
    result = results[0]
    if not isinstance(result.get("response"), str) or not result["response"].strip():
        raise ValueError("Gemini 返回的原评语为空。")
    return {"model": reported_model, **{key: result[key] for key in (
        "conversation_id", "status", "response", "usage", "duration_seconds", "num_turns"
    ) if key in result}}


def run(source, output):
    if output.exists():
        raise FileExistsError(f"回执已存在，请使用下一版本文件名：{output}")
    data = source.read_bytes()
    material = data.decode("utf-8-sig")
    if not material.strip():
        raise ValueError("送审文本为空。")
    output.parent.mkdir(parents=True, exist_ok=True)
    receipt = review(material)
    receipt["input_sha256"] = hashlib.sha256(data).hexdigest()
    receipt["received_at"] = datetime.now(timezone.utc).isoformat()
    # 先写完临时文件，再原子创建最终路径，避免留下半份回执或覆盖并发结果。
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staged = Path(temp) / "receipt.json"
        staged.write_text(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        if os.name == "nt":
            staged.rename(output)
        else:
            os.link(staged, output)


if __name__ == "__main__":
    if os.name == "nt":
        for stream in (sys.stdout, sys.stderr):
            if not stream.isatty():
                stream.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="UTF-8 送审文本路径")
    parser.add_argument("output", type=Path, help="新建的 JSON 回执路径")
    args = parser.parse_args()
    try:
        run(args.source, args.output)
    except (OSError, ValueError, KeyError, TypeError, subprocess.TimeoutExpired) as exc:
        print(f"验收调用失败：{exc}", file=sys.stderr)
        sys.exit(1)
    print(f"Gemini 回执已保存：{args.output}")
