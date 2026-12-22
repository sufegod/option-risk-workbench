"""对两份新报告按原顺序重测问答计算范围。仅在 qa_demo_stack --calculations 下显式 --live 运行。"""
from tools.validation import check_qa_calculations

# 与原记录 sequence 15–24 及十题参考答案逐字比对过，运行时无需连接正式问答库。
ORIGINAL = [
    "1月和3月的绝对Vega合计占全仓的多少？请展示计算过程。",
    "认购合约10012949和10012167的IV相差多少？按1月减3月计算。",
    "过去一年，RR25和期限结构同时触发预警的交易日有多少个？分别是哪几天？",
    "请画出最近20个交易日RR25日变化的走势图，并列出每天的数据。",
    "如果把1月的两份空头持仓各减半，组合的风险敞口会发生什么变化？",
    "那3月的持仓也减半呢？",
    "在此基础上，再假设IV整体上升2个百分点，组合会亏损多少钱？",
    "对比S02轻度、中度和重度三种情景，市场预警等级和组合模拟损益分别是多少？",
    "如果全部持仓减半，同时将S02调整为重度，与只减仓、只改变冲击强度相比，结果有什么区别？",
    "如果不导入持仓，再对比这三种冲击强度呢？",
]
NUMBERED = [(f"Q{i:02}", question) for i, question in enumerate(ORIGINAL, start=1)]
QUESTIONS = {
    "real": [
        *NUMBERED[:7],
        ("B01", ORIGINAL[2].split("分别")[0]),
        ("B02", "分别是哪几天？"),
        ("B03", "过去一年，RR25和期限结构各自预警几天？"),
        ("B04", "过去一年，RR25或期限结构预警几天？"),
    ],
    "sim": [
        *NUMBERED[7:],
        ("B05", "如果不导入持仓，再对比这三个档位呢？"),
        ("B06", "用原持仓，只比较S02轻度与重度，市场等级和模拟损益分别是多少？"),
        ("B07", "如果不导入持仓呢？"),
        ("B08", "对比S02、S03、S04的重度，市场等级分别是多少？"),
        ("B09", "对比S01轻中重三档，市场等级分别是多少？"),
        ("B10", "用原持仓，对比S03轻度、中度和重度的市场等级。"),
        ("B11", "那只看轻度和重度，不看中度呢？"),
    ],
}


def verify_inputs(kind, info):
    """在提交问答前核对原任务的快照、预设、持仓和模型设置。"""
    assert (info["model"], info["reasoning_effort"]) == ("gemini-4-neon", "medium")
    if kind == "real":
        assert (info["source"], info["as_of"]) == ("real", "2026-11-30")
        assert info["data_id"] == "mkt-real-20261130-18c84f55c0ee17eb84095cc8e333ffc8f5c5789bbe32873f29d4fa5da70d4b99"
        assert info["workbench"]["portfolio"] == "P01" and info["workbench"]["quantities"] is None
    else:
        assert (info["source"], info["as_of"]) == ("simulated", "2026-11-13")
        assert info["data_id"] == "mkt-simulated-20261113-91570fbdf835f1eccee1aecad83ba61856b2a373fe8f27bd2dd999371b4ed3a0"
        sim = info["simulation"]
        assert (sim["scenario"], sim["strength"], sim["portfolio"], sim["quantities"]) == ("S02", "medium", "P02", None)


if __name__ == "__main__":
    check_qa_calculations.main(questions=QUESTIONS, prefix="计算范围", verify_inputs=verify_inputs,
                               screenshots=None, description=__doc__)
