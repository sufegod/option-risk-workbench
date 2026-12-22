"""报告问答自主规划测试与隔离联调共用的提问、历史核查和排序试算计划。"""
QUESTIONS = {
    "link": "今天和我的持仓关联更明显的是哪项预警？此前 20 个交易日它有几天预警？",
    "rank": "先找出全仓绝对 Gamma 贡献最大的两笔，再把这两笔持仓减半，试算调整后的净 Gamma。",
    "empty": "只看预警区域内绝对 Gamma 贡献前两笔，试算减半后的全仓净 Gamma。",
    "direct": "这份报告的综合预警是几级？只告诉我等级。",
    "named": "此前20个交易日截面集中度有多少天预警？",
    "whole": "全仓绝对Gamma贡献前两笔各减半，试算剩余持仓净Gamma。",
}
HIST = {"operations":["history"], "history":{"relation":"single","outputs":["count"]}, "metric":"Conc"}
RANK = {"operations":["rank","scenario"],"scenario":{"dimension":"unspecified", "requested_count":None,
        "explicit_levels":[], "explicit_scenarios":[], "portfolio_mode":"adjust"}}
