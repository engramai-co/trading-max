import { expect, test } from "vitest";
import { renderToolField } from "./figures";

test("account citations date live unrealised P&L separately from realised P&L", () => {
  const component = {
    scope: "invest", pnl_as_of: "2026-08-01", unrealized_pnl_as_of: "2026-08-02",
    unrealized_pnl_gbp: 20, realized_pnl_gbp: 5,
  };
  const output = { status: "ok", scope: "invest", data: { unrealized_pnl_gbp: 20, components: [component] } };
  const render = (field: string) => renderToolField(
    "portfolio_overview", output, "/data/components/0/" + field, "en", "UTC",
  );
  expect(render("unrealized_pnl_gbp")).toContain("2026-08-02");
  expect(renderToolField("portfolio_overview", output, "/data/unrealized_pnl_gbp", "en", "UTC")).toContain("2026-08-02");
  expect(render("realized_pnl_gbp")).toContain("2026-08-01");
  component.unrealized_pnl_as_of = "";
  expect(render("unrealized_pnl_gbp")).toContain("2026-08-01");
});
