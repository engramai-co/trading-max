"""Owner-facing wording shared by the private dashboard and the weekly digest."""

from typing import NamedTuple

SAFETY_CHECKS = (
    ("host_guard", "Host 防护"),
    ("api_sqlite", "SQLite · API"),
    ("worker_sqlite", "SQLite · Worker"),
)


class Guidance(NamedTuple):
    title: str
    effect: str
    action: str
    source: bool = False

    @property
    def headline(self):
        return self.effect.removesuffix("。") if self.source else self.title

    @property
    def advice(self):
        return self.action if self.source else self.effect + self.action


SOURCES = {
    "source:broker_live": (
        "账户余额和持仓",
        "账户总览可能仍是旧数据。",
        "先在券商端核对余额和持仓，再看账户的同步时间。",
    ),
    "source:broker_reconciliation": (
        "交易对账",
        "最近的成交或出入金可能尚未计入。",
        "先对照券商流水，等本次对账结束再看净值。",
    ),
    "source:performance": (
        "收益数据",
        "收益曲线可能还没计入最新变动。",
        "先核对收益页的截止日期，等重算结束再比较。",
    ),
    "source:alert_quotes_held": (
        "持仓报价",
        "持仓提醒可能延迟或漏发。",
        "请直接向券商核对持仓现价。",
    ),
    "source:alert_quotes_watchlist": (
        "自选股报价",
        "自选股提醒可能延迟或漏发。",
        "如果正在等价格提醒，请先在券商端核对现价。",
    ),
    "source:sector_boards": (
        "板块行情",
        "板块涨跌幅和排名可能不完整。",
        "先核对板块成分股的报价时间。",
    ),
    "source:research_market": (
        "研究页行情",
        "研究页的报价可能未更新。",
        "先核对研究页的报价时间和上市市场。",
    ),
    "source:research_technical": (
        "技术指标",
        "技术指标可能少算最近一天。",
        "先核对指标日期和最近一个交易日。",
    ),
    "source:research_fundamentals": (
        "公司财务数据",
        "估值可能仍按上期财报计算。",
        "先核对财报所属季度和披露日期。",
    ),
    "source:research_news": (
        "公司新闻",
        "研究页可能遗漏近期新闻。",
        "需要核实时，请查看公司最新公告。",
    ),
    "source:macro_calendar": ("宏观日历", "日历可能漏掉近期事件。", "先向发布机构核对事件时间。"),
}
ISSUES = {
    "data_source_stale": Guidance(
        "数据更新滞后", "页面可能仍显示旧值。", "先核对受影响页面的数据时间。"
    ),
    "data_source_partial": Guidance(
        "部分数据未核实", "部分记录可能缺失。", "先核对数据来源和覆盖范围。"
    ),
    "worker_stalled": Guidance(
        "采集程序停止响应", "排队的更新可能暂停。", "先查看 Mac mini 上的采集进程和任务队列。"
    ),
    "account_refresh_failed": Guidance(
        "账户同步失败",
        "总览可能仍显示上次同步的数值。",
        "先在账户设置中查看上次成功同步的时间和失败原因。",
    ),
    "disk_space_low": Guidance(
        "磁盘可用空间不足", "新快照可能无法写入。", "先检查 Mac mini 的剩余空间和增长最快的目录。"
    ),
    "backup_overdue": Guidance("备份逾期", "最近的改动可能无法恢复。", "先核对最近可用的恢复点。"),
    "model_spend_limit": Guidance(
        "模型预算不足，请求被拒", "MaxAI 请求可能受限。", "先核对模型用量和预算重置时间。"
    ),
    "assistant_turn_failed": Guidance(
        "MaxAI 对话失败", "此次提问没有得到完整回复。", "先检查模型连接，再重试。"
    ),
    "assistant_tool_partial_failure": Guidance(
        "MaxAI 部分工具失败", "回答可能遗漏数据。", "先核对回答引用的数据来源。"
    ),
    "assistant_turn_recovered": Guidance(
        "MaxAI 重试后恢复", "本次回复耗时可能增加。", "暂时无需操作，留意是否反复重试。"
    ),
    "service_restart_loop": Guidance(
        "服务反复重启", "请求可能间歇失败。", "先核对最近的部署时间和进程退出原因。"
    ),
    "diagnostics_rule_failed": Guidance(
        "诊断检查未完成", "本轮未能检查全部项目。", "下一轮仍未完成时，查对应的诊断规则。"
    ),
    "diagnostics_store_unavailable": Guidance(
        "诊断记录无法读取", "无法核对历史问题。", "先检查诊断库的可读性和磁盘空间。"
    ),
    "diagnostics_round_timeout": Guidance(
        "诊断轮次超时", "部分问题可能未被发现。", "下一轮仍超时时，查看超时发生的阶段。"
    ),
    "diagnostics_monitoring_gap": Guidance(
        "监控中断", "这段时间的运行情况无法确认。", "先检查诊断进程和最后成功时间。"
    ),
}
SPECIAL = {
    ("worker_stalled", "worker:live"): Guidance(
        "实时采集程序停止响应", "盘中报价可能停止更新。", "先检查实时任务队列和进程心跳。"
    ),
    ("worker_stalled", "worker:analysis"): Guidance(
        "分析任务停滞", "新的分析结果可能延迟。", "先检查分析任务的进度和队列。"
    ),
    ("disk_space_low", "storage:filings"): Guidance(
        "披露文件缓存超过 64 MB",
        "缓存超过预算，未必是整机空间不足。",
        "先查看缓存清理任务和磁盘余量。",
    ),
    ("diagnostics_rule_failed", "rule:worker"): Guidance(
        "采集程序检查未完成",
        "本轮无法确认采集程序是否正常。",
        "下一轮仍未完成时，检查采集程序的心跳和任务队列。",
    ),
    ("diagnostics_rule_failed", "rule:data_freshness"): Guidance(
        "数据新鲜度检查未完成",
        "本轮无法确认数据是否及时更新。",
        "下一轮仍未完成时，查看新鲜度检查耗时。",
    ),
}
SUBJECTS = {
    "service:api": "API",
    "service:worker": "Worker",
    "model:daily": "每日",
    "model:monthly": "每月",
    "refresh:performance": "收益",
    "refresh:cfd": "CFD",
}
FAULTS = {
    "network": ("无法连接 Mac mini", "先确认 Mac mini 在线，再检查两端的 Tailscale 连接。"),
    "service": ("Mac mini 可达，Hub 无响应", "先检查 Mac mini 上的 Hub 服务是否在运行。"),
    "auth": ("Hub 拒绝了探针凭据", "先检查探针的只读凭据是否有效。"),
    "partial": ("部分检查未完成", "等下一轮检查后刷新，未检查的项目仍有可能出问题。"),
    "stale": ("Hub 诊断数据过期", "先检查 Hub 的诊断任务是否还在更新。"),
    "evaluation": ("Hub 尚未完成诊断", "等下一轮检查后刷新。"),
    "inconsistent": ("两路诊断数据无法核对", "等下一轮重新核对，若持续出现再查诊断接口。"),
    "silent": ("超过六分钟没有新观测", "先检查 OVH 上的探针定时任务。"),
    "readback": ("管理页未确认最新一轮数据", "先刷新看板，若仍未更新再检查 OVH 上的管理服务。"),
}
UNKNOWN = Guidance("未知问题", "暂时无法判断影响。", "请在运维看板展开查看诊断记录。")


def guidance(row):
    code, subject = row["code"], row["subject"]
    if (code, subject) in SPECIAL:
        return SPECIAL[code, subject]
    if subject in SOURCES and code in ("data_source_partial", "data_source_stale"):
        name, effect, action = SOURCES[subject]
        if (
            code == "data_source_partial"
            and subject == "source:performance"
            and (count := row["stale_price_count"])
        ):
            return Guidance(
                f"持仓价格超过 7 天没更新（{count} 只）",
                "收益曲线可能沿用了旧收盘价。",
                "请核对券商报价和行情源的最新收盘价。",
            )
        state = "未完全核实" if code == "data_source_partial" else "更新滞后"
        return Guidance(name + state, effect, action, source=True)
    info = ISSUES.get(code, UNKNOWN)
    if subject in SUBJECTS and code in (
        "service_restart_loop",
        "model_spend_limit",
        "account_refresh_failed",
    ):
        return info._replace(title=SUBJECTS[subject] + " " + info.title)
    return info


def priority(row):
    severity = {"outage": 0, "degraded": 1, "minor": 2}.get(row["impact"], 1)
    key = row["subject"]
    if key.startswith(("refresh:", "worker:", "service:", "source:broker_")):
        domain = 0
    elif key in ("source:performance", "source:alert_quotes_held", "source:alert_quotes_watchlist"):
        domain = 1
    else:
        domain = 2
    return severity, domain, row["started"], key


def elapsed(seconds):
    minutes = max(seconds, 0) // 60
    if minutes < 1:
        return "不到 1 分钟"
    if minutes < 60:
        return f"{minutes} 分钟"
    hours, mins = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时" + (f" {mins} 分钟" if mins else "")
    days, hours = divmod(hours, 24)
    return f"{days} 天" + (f" {hours} 小时" if hours else "")
