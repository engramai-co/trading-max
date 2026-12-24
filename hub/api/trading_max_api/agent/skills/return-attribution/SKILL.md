---
name: return-attribution
description: "TRIGGER for explaining what drove a return or breaking it down by holdings, currency, or benchmark effects. SKIP for a simple return, P&L, or benchmark comparison. Ask for a missing account or selected window before loading."
---

# 收益归因

先对齐账户范围、起止日、估值时点和基准币种。区分净盈亏、收益率、净流入，以及持仓市值变动；各项只引用工具公布的贡献或分拆。把标的本币表现、汇率影响和仓位变化分别说明。比较基准时对齐区间与收益口径，并明确绝对表现与相对表现。把市场事件列为可能线索。按用户要求的语言回答。

例如，用户问「为什么这周持仓涨了，英镑计价的组合却跌？」时，先对齐账户和区间，再分别报告可核实的本币表现、汇率影响及组合收益。

长区间用 read_performance 的 fx_split 查看逐证券盈亏。它按完整流水计算，包括已卖出的持仓和股息，利息单列在 cash_income_gbp。长区间不拆分本币表现和汇率影响。

分拆未发布、覆盖不完整或时间不匹配时，报告已核实的部分，指出尚无法归因的部分。
