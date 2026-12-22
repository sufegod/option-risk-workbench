"""业务工具目录。每个处理函数接收 ToolRequest，返回可经 GatewayResult 校验的结果。"""
from riskapp.integrations.mcp.business_tools import assess_market, get_iv_surface, save_report, search_cases

BUSINESS_TOOLS = {
    "market": {"get_iv_surface": ("按日期及来源读取一份本地 50ETF 期权快照，返回数据引用与质量摘要。", get_iv_surface)},
    "risk": {"assess_market": ("按本次快照和历史基线计算风险特征、模拟持仓与正式等级。", assess_market)},
    "case": {"search_cases": ("按触发指标和方向查询该交易日以前的相似事件。", search_cases)},
    "report": {"save_report": ("校验量化依据，归档同源 JSON 和中文 Markdown。", save_report)},
}
