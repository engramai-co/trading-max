import { captureCitation, dismissCitation, previewCitation } from "./citation-preview";
import historicalEvents from "../tests/fixtures/historical-events.json";
import historicalDividend from "../tests/fixtures/historical-dividend.json";
import AxeBuilder from "@axe-core/playwright";
import { expect, test, type Locator, type Page } from "@playwright/test";
import { join } from "node:path";
import type { DashboardLens } from "../lib/types";
import { backendFixture } from "../tests/loading/fixtures";
import { ASSISTANT_NAME } from "../workspace/assistant-settings";
import { formatCalendarDate } from "../ui/formatters";

async function assistantShortcut(page: Page) {
  const apple = await page.evaluate(() => /Macintosh|MacIntel|iPhone|iPad|iPod/i.test(navigator.userAgent));
  await expect(page.locator("[data-assistant-trigger]")).toHaveAttribute("aria-keyshortcuts", apple ? "Meta+J" : "Control+J");
  await page.keyboard.press(apple ? "Meta+j" : "Control+j");
}

function line(section: string, source: string, tool: string, zh: string, en: string) {
  return {section, zh, en, evidence: { source, tool, arguments: {range:"1W", ticker:"SYNT"}, evidenceId:"ev_example" }};
}
async function fixtures(page: Page, ready = true) {
  await page.route("**/api/backend/**", route => {
    const url = new URL(route.request().url());
    if (url.pathname.endsWith("/profile")) return route.fulfill({json:{...backendFixture(url) as object,assistantVisible:true,assistantEnabled:ready}});
    if (url.pathname.endsWith("/assistant/status")) return route.fulfill({json:{ ready, code: ready ? null : "assistant_disabled" }});
    if (url.pathname.endsWith("/reading")) return route.fulfill({contentType:"application/x-ndjson", body:JSON.stringify({type:"result",reading:{
      role: url.pathname.includes("weekly") ? "weekly" : "daily", version:"synthetic", asOf:"2026-01-30T20:00:00Z",
      lines:[line("market","market","compare_benchmarks","组合与 VOO 同期回报接近。","The portfolio tracked VOO over the shared period."),
        {...line("portfolio","account","period_performance","本期净盈亏 £18.40。","Period net P&L was £18.40."),
          evidence:{source:"account",tool:"period_performance",evidenceId:"ev_brief",arguments:{
            scope:"broker_total",date:"2026-01-30",range:"1D",metric:"period_pnl_gbp",
            start:"2026-01-30",end:"2026-01-30",snapshotId:"synthetic-loading"}}},
        line("events","review","recent_decisions","本周有一笔 SYNT 买入记录。","One SYNT purchase was recorded this week."),
        {...line("next","calendar","upcoming_events","2026-02-03 · JP · 消费者价格","2026-02-03 · JP · Consumer prices"),
          evidence:{source:"calendar",tool:"upcoming_events",evidenceId:"ev_cal",arguments:{
            date:"2026-02-03",instant:"2026-02-04T08:30:00+09:00",url:"https://example.org/calendar"}},
          related:[
            {...line("next","financials","upcoming_events","2026-02-04 – 2026-02-06 · SYNT 预计财报","2026-02-04 – 2026-02-06 · SYNT estimated earnings"),
              evidence:{source:"financials",tool:"upcoming_events",evidenceId:"ev_earnings",arguments:{snapshotId:"saved",eventId:"ev_window",date:"2026-02-04",endDate:"2026-02-06",event:"earningsWindow",holdingTicker:"SYNT"}}},
            {...line("next","disclosure","upcoming_events","2026-02-09 · SYNT 除息","2026-02-09 · SYNT ex-dividend"),
              evidence:{source:"disclosure",tool:"upcoming_events",evidenceId:"ev_ex",arguments:{snapshotId:"saved",eventId:"ev_ex",date:"2026-02-09",event:"exDividend",holdingTicker:"SYNT"}}},
          ]}],
    }})+"\n"});
    if (url.pathname.endsWith("/assistant/chat")) {
      const {scope, range, snapshotId} = route.request().postDataJSON().context;
      const chunks = [{type:"start", messageId:"a1"}, {type:"start-step"},
        {type:"tool-input-available",toolCallId:"p",toolName:"period_performance",input:{}},
        {type:"tool-output-available",toolCallId:"p",output:{evidence_id:"ev_period",status:"partial",scope,snapshot_id:snapshotId,bound_arguments:{scope,range,snapshotId},data:{period_pnl_gbp:21.5,window_start:"2026-11-12",window_end:"2026-11-13",coverage:"partial"}}},
        {type:"text-start",id:"t1"},
        {type:"text-delta",id:"t1",delta:"{{/data/period_pnl_gbp}} [ev_period]\n{{cash-flows}} [inference]"},{type:"text-end",id:"t1"}, {type:"finish-step"}, {type:"finish",finishReason:"stop"}];
      return route.fulfill({headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},body:chunks.map(c=>"data: "+JSON.stringify(c)+"\n\n").join("")+"data: [DONE]\n\n"});
    }
    if (url.pathname.endsWith("/conversations")) return route.fulfill({json:[]});
    const json = backendFixture(url);
    return route.fulfill({status:json === undefined ? 404:200, json:json??{}});
  });
  await page.route("**/api/logos/**", route => route.abort());
}
test.skip(!process.env.PLAYWRIGHT_BASE_URL?.startsWith("http://127.0.0.1:"), "Requires an isolated web build.");
test("disabled entry explains consent and links to Settings", async ({ page }, info) => {
  await fixtures(page, false);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel.getByRole("link")).toHaveAttribute("href", "/settings?tab=assistant");
  await expect(panel).toContainText("设置");
  await expect(panel.getByRole("link")).toBeInViewport();
  await expect(panel).toHaveCSS("position","fixed");
  await expect(page.locator(".mx-digest")).toHaveCount(0);
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-disabled-settings-hint.png")});
  await page.keyboard.press("Escape");
  await expect(panel).toBeHidden();
});
test("an unavailable complex model keeps the sidebar closed to chat while quick readiness stays positive", async ({ page, isMobile }) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/status", (route) => route.fulfill({
    json: { ready: false, code: "provider_not_configured", quickReady: true, quickModel: "quick-model", complexModel: null },
  }));
  await page.goto("/");
  const entry = page.locator("[data-assistant-trigger]");
  if (isMobile) await entry.tap();
  else await entry.click();
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel.getByRole("link")).toHaveAttribute("href", "/settings?tab=assistant");
  await expect(page.locator(".mx-digest")).toHaveCount(0);
  await expect(panel.locator(".mx-assistant-composer")).toBeHidden();
  await expect(panel).not.toContainText("quick-model");
});

test("the Overview brief has a heading above its four subsection headings", async ({ page }) => {
  await fixtures(page);
  await page.goto("/");
  const digest = page.locator(".mx-digest");
  await expect(digest.getByRole("heading", { level: 2, name: "日报" })).toBeAttached();
  await digest.locator(".mx-digest-toggle").press("Enter");
  await expect(digest.getByRole("heading", { level: 3 })).toHaveText(["市场", "你的组合", "事件", "接下来"]);
});

test("explicit follow-up keeps its scope, conversation and draft", async ({ page }, info) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/status", (route) => route.fulfill({
    json: { ready: true, quickModel: "quick-model", complexModel: "complex-model" },
  }));
  await page.goto("/");
  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  const question = digest.locator(".mx-reading-actions button").first();
  const wording = await question.innerText();
  if (info.project.name === "desktop") {
    await page.locator("[data-assistant-trigger]").click();
    await expect(page.locator(".mx-assistant-composer textarea")).toBeVisible();
  }
  await question.focus();
  await question.press("Enter");
  const input = page.locator(".mx-assistant-composer textarea");
  await expect(input).toHaveValue(wording);
  await expect(input).toBeFocused();
  await expect(page.locator(".mx-assistant-current-model")).toHaveText("complex-model");
  const sends: string[] = [];
  page.on("request", r => {
    if (new URL(r.url()).pathname.endsWith("/assistant/chat")) sends.push(r.url());
  });
  await input.dispatchEvent("keydown", { key: "Enter", code: "Enter", isComposing: true });
  await input.dispatchEvent("keydown", { key: "Enter", code: "Enter", isComposing: false, keyCode: 229 });
  await expect(input).toHaveValue(wording);
  expect(sends).toEqual([]);
  const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await input.press("Enter");
  const request = await sent;
  const body = request.postDataJSON();
  expect(body.context).toMatchObject({page:"overview",role:"daily",scope:"broker_total"});
  expect(body.messages).toHaveLength(1);
  await expect(page.locator(".mx-assistant-user-bubble")).toHaveCSS("tab-size", "8");
  await expect(page.locator(".mx-turn-assistant")).toContainText("本期净盈亏 £21.50");
  expect(sends).toHaveLength(1);
  const liveReply = page.locator("#mx-assistant-panel [data-assistant-announcement]");
  await expect(liveReply).toHaveCount(1);
  await expect(liveReply).toHaveText("回复已就绪。");
  const reply = page.locator(".mx-turn-assistant");
  await expect(reply).toContainText(formatCalendarDate("2026-11-12", "zh") + " – " + formatCalendarDate("2026-11-13", "zh"));
  const moneySource = page.locator(".mx-turn-assistant").getByRole("button", {name:/^账户 /});
  const moneyLink = await previewCitation(page, moneySource);
  await expect(moneyLink).toHaveAttribute("href", "/analytics?view=money&range=1D&moneyFrom=2026-11-12&moneyTo=2026-11-13&snapshotId=synthetic&evidence=period_performance&field=%2Fdata%2Fperiod_pnl_gbp");
  await page.keyboard.press("Escape");
  await expect(reply).toContainText("覆盖不完整");
  expect(new URL(request.url()).searchParams.get("format")).toBe("references");
  await expect(page.locator(".mx-turn-assistant")).not.toContainText("{{");
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-verified-figure.png")});
  await input.fill("Draft retained");
  if (info.project.name === "desktop") {
    const pageBox = await page.locator("#main-content").boundingBox();
    const panelBox = await page.locator("#mx-assistant-panel").boundingBox();
    expect(pageBox!.x + pageBox!.width).toBeLessThanOrEqual(panelBox!.x);
    await page.locator(".mx-sidebar a[href='/holdings']").click();
    await expect(input).toHaveValue("Draft retained");
    await expect(page.locator(".mx-assistant-scope")).toContainText("持仓");
  }
  await assistantShortcut(page);
  await expect(input).toBeHidden();
  await assistantShortcut(page);
  await expect(input).toHaveValue("Draft retained");
  await expect(page.locator(".mx-turn-assistant")).toContainText("本期净盈亏 £21.50");
});
for (const language of ["zh", "en"]) for (const theme of ["light", "dark"] as const) {
  test("brief and sidebar " + language + " " + theme, async ({ page }, info) => {
    if (info.project.name === "mobile") await page.setViewportSize({width:390,height:844});
    await page.addInitScript((scheme) => localStorage.setItem("mantine-color-scheme-value", scheme), theme);
    await page.emulateMedia({colorScheme:theme,reducedMotion:"reduce"});
    await page.addInitScript(lang => {
      localStorage.setItem("trading_max-locale",lang);
      localStorage.setItem("trading_max-time-zone","Asia/Tokyo");
    },language);
    await fixtures(page);
    await page.goto("/");
    await expect(page.locator("html")).toHaveAttribute("data-tm-color-scheme", theme);
    const digest = page.locator(".mx-digest");
    await expect(digest.locator(".mx-digest-toggle")).toHaveAttribute("aria-expanded","false");
    await expect(digest.locator(".mx-digest-summary")).toContainText("£18.40");
    await digest.locator(".mx-digest-toggle").click();
    await expect(digest.locator(".mx-reading-line")).toHaveCount(4);
    const comingUp = digest.locator(".mx-digest-grid > div").last();
    await expect(comingUp).toContainText(language === "zh" ? /2026年2月4日.*08:30/ : /4 Feb 2026.*08:30/);
    const sources = comingUp.locator("button.mx-reading-source");
    await expect(sources).toHaveText(language === "zh" ? [/^日历/, /^财报/, /^披露/] : [/^Calendar/, /^Financials/, /^Disclosure/]);
    await expect(await previewCitation(page, sources.first())).toHaveAttribute("href","https://example.org/calendar");
    await page.keyboard.press("Escape");
    const locale = language === "zh" ? "zh" : "en";
    await expect(comingUp).toContainText(formatCalendarDate("2026-02-04", locale) + " – " + formatCalendarDate("2026-02-06", locale));
    await captureCitation(page, digest.locator("button.mx-reading-source").first(), ["overview",info.project.name,language,theme].join("-"));
    const shots = process.env.ASSISTANT_SCREENSHOTS;
    await digest.evaluate(el => el.scrollIntoView({block:"center",behavior:"instant"}));
    if (shots) await page.screenshot({path:join(shots, info.project.name+"-"+language+"-"+theme+"-brief.png")});
    await page.locator("[data-assistant-trigger]").click();
    const panel = page.locator("#mx-assistant-panel");
    await expect(panel.locator("textarea")).toHaveAttribute("placeholder", language === "zh" ? "给 "+ASSISTANT_NAME+" 发消息…" : "Message "+ASSISTANT_NAME+"…");
    await expect(panel.locator(".mx-assistant-questions button")).toHaveCount(3);
    expect((await new AxeBuilder({page}).include("#mx-assistant-panel").analyze()).violations).toEqual([]);
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= innerWidth + 1)).toBe(true);
    if (shots) await page.screenshot({path:join(shots, info.project.name+"-"+language+"-"+theme+"-sidebar.png")});
    if (process.env.TM_CITATION_SHOTS) {
      const composer = panel.locator("textarea");
      await composer.fill(language === "zh" ? "这段时间的净盈亏是多少？" : "What was net P&L over this period?");
      await composer.press("Enter");
      await captureCitation(page, panel.locator(".mx-turn-assistant button.mx-reading-source"), ["sidebar",info.project.name,language,theme].join("-"));
    }
  });
}
test("saved history loads and deletes a conversation", async ({page}) => {
  await fixtures(page);
  let erased = false;
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json: erased ? [] : [{id:"prior",title:"Synthetic prior turn"}]}));
  await page.route("**/api/backend/assistant/conversations/prior", route => {
    if (route.request().method() === "DELETE") {
      erased = true;
      return route.fulfill({ status:204, body:"" });
    }
    return route.fulfill({json:{id:"prior",messages:[{id:"u",role:"user",parts:[{type:"text",text:"Historical question"}]}]}});
  });
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button", {name:"历史对话"}).click();
  await expect(page.getByRole("button", {name:"返回对话"})).toBeFocused();
  await page.getByRole("button", {name:"Synthetic prior turn", exact:true}).click();
  await expect(page.locator(".mx-turn-user")).toHaveText("Historical question");
  await page.getByRole("button", {name:"历史对话"}).click();
  await page.getByRole("button", {name:"删除对话 · Synthetic prior turn"}).click();
  const dialog = page.getByRole("alertdialog", {name:"删除对话"});
  await expect(dialog).toContainText("Synthetic prior turn");
  await expect(dialog.getByRole("button", {name:"取消", exact:true})).toBeFocused();
  await dialog.getByRole("button", {name:"删除", exact:true}).click();
  await expect(page.locator("#mx-assistant-panel")).toContainText("暂无已保存的对话。");
  await page.getByRole("button", {name:"返回对话"}).click();
  await expect(page.locator(".mx-turn-user")).toHaveCount(0);
});
test("stopping a turn restores its question and evidence points to the selected page", async ({page}) => {
  await fixtures(page);
  const { promise: hold, resolve: finish } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/chat*", async route => {
    await hold;
    await route.abort().catch(() => undefined);
  });
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const input = page.getByRole("textbox", {name:"消息"});
  try {
    await input.fill("Show this period");
    await expect(page.getByRole("button", { name: "发送", exact: true })).toBeEnabled();
    await input.press("Enter");
    await page.getByRole("button", {name:"停止",exact:true}).click();
    await expect(input).toHaveValue("Show this period");
  } finally { finish(); }
  await page.getByRole("button", {name:"关闭侧栏"}).click();
  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  await (await previewCitation(page, digest.getByRole("button", {name:/^账户 /}))).click();
  await expect(page).toHaveURL(/analytics.*evidence=period_performance/);
  await expect(page.locator("[data-assistant-evidence]")).toBeVisible();
});

test("stopping before the first verified block keeps the same status after reload", async ({page}) => {
  await fixtures(page);
  const push = await holdNextChatStream(page);
  let stopped = false;
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({ json: [{ id: "saved", title: "Saved chat" }] }));
  await page.route("**/api/backend/assistant/conversations/saved", route => route.fulfill({ json: { id: "saved", messages: [
    { id: "question", role: "user", parts: [{ type: "text", text: "First question" }] },
    { id: "answer", role: "assistant", parts: [{ type: "data-maxai-block", data: {
      attempt_id: "att_saved", block_id: "blk_saved", seq: 1, text: "First answer.", citations: [],
    } }] },
    ...(stopped ? [
      { id: "follow-up", role: "user", parts: [{ type: "text", text: "Next question" }] },
      { id: "interrupted", role: "assistant", parts: [{ type: "data-turn-outcome", data: {
        attempt_id: "att_interrupted", outcome: "interrupted",
      } }] },
    ] : []),
  ] } }));
  const panel = page.locator("#mx-assistant-panel");
  const openSaved = async () => {
    await page.locator("[data-assistant-trigger]").click();
    await panel.getByRole("button", { name: "历史对话" }).click();
    await panel.getByRole("button", { name: "Saved chat", exact: true }).click();
  };

  await page.goto("/");
  await openSaved();
  const input = panel.locator(".mx-assistant-composer textarea");
  await input.fill("Next question");
  await panel.getByRole("button", { name: "发送", exact: true }).click();
  await push([{ type: "start", messageId: "interrupted" }]);
  await panel.getByRole("button", { name: "停止", exact: true }).click();
  const status = panel.locator(".mx-assistant-turn-status");
  await expect(status).toHaveText("已停止");
  stopped = true;
  await page.reload();
  await openSaved();
  await expect(status).toHaveText("已停止");
});

test("weekly follow-ups retain the reading context after navigation and stop", async ({page}, info) => {
  await fixtures(page);
  await page.goto("/?scope=invest&range=3M");
  const digest = page.locator(".mx-digest");
  await digest.getByRole("button", {name:"周报",exact:true}).click();
  await digest.locator(".mx-digest-toggle").click();
  await digest.locator(".mx-reading-actions button").first().click();
  const input = page.locator(".mx-assistant-composer textarea");
  const draft = await input.inputValue();
  if (info.project.name === "desktop") {
    await page.locator(".mx-sidebar a[href='/holdings']").click();
  } else {
    await page.locator("#mx-assistant-panel").getByRole("button", {name:"关闭侧栏"}).click();
    await page.locator("a[href='/holdings']:visible").first().click();
    await page.locator("[data-assistant-trigger]").click();
  }
  await expect(page).toHaveURL(/\/holdings$/);
  const { promise: held, resolve: release } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/chat*", async route => {await held; await route.abort().catch(() => {});});
  try {
    for (let i = 0; i < 2; i++) {
      const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
      await input.press("Enter");
      expect((await sent).postDataJSON().context).toMatchObject({role:"weekly",page:"overview",scope:"broker_total",range:"1W",snapshotId:"synthetic",object:{benchmark:"VOO"}});
      await page.getByRole("button",{name:"停止", exact:true}).click();
      await expect(input).toHaveValue(draft);
      await expect(page.getByRole("button",{name:"发送", exact:true})).toBeEnabled();
    }
  } finally {release();}
});

test("stopping a second weekly turn after navigating keeps the reading context for retry", async ({page}, info) => {
  await fixtures(page);
  let finishNavigation: () => void = () => {};
  if (info.project.name === "desktop") {
    const { promise: navigation, resolve } = Promise.withResolvers<void>();
    finishNavigation = resolve;
    await page.route(url => url.pathname === "/holdings", async route => {
      await navigation;
      await route.continue().catch(() => {});
    });
  }
  await page.goto("/?scope=invest&range=3M");
  const digest = page.locator(".mx-digest");
  await digest.getByRole("button", {name:"周报", exact:true}).click();
  await digest.locator(".mx-digest-toggle").click();
  await digest.locator(".mx-reading-actions button").first().click();
  const input = page.locator(".mx-assistant-composer textarea");
  const weeklyContext = {role:"weekly", page:"overview", scope:"broker_total", range:"1W", snapshotId:"synthetic", object:{benchmark:"VOO"}};
  const firstSent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await input.press("Enter");
  expect((await firstSent).postDataJSON().context).toMatchObject(weeklyContext);
  await expect(page.locator(".mx-turn-assistant")).toContainText("本期净盈亏 £21.50");
  await expect(page.getByRole("button", {name:"发送", exact:true})).toBeDisabled();

  const { promise: held, resolve: release } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/chat*", async route => {await held; await route.abort().catch(() => {});});
  try {
    const followUp = "Which holding moved most that week?";
    await input.fill(followUp);
    const secondSent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
    await input.press("Enter");
    expect((await secondSent).postDataJSON().context).toMatchObject(weeklyContext);
    if (info.project.name === "desktop") {
      await page.locator(".mx-sidebar a[href='/holdings']").click();
      await expect(page).toHaveURL(/\/\?scope=invest&range=3M$/);
    } else {
      await page.locator("#mx-assistant-panel").getByRole("button", {name:"关闭侧栏"}).click();
      await page.locator("a[href='/holdings']:visible").first().click();
      await expect(page).toHaveURL(/\/holdings$/);
      await page.locator("[data-assistant-trigger]").click();
    }
    await page.getByRole("button", {name:"停止", exact:true}).click();
    finishNavigation();
    await expect(page).toHaveURL(/\/holdings$/);
    await expect(input).toHaveValue(followUp);
    await expect(page.getByRole("button", {name:"发送", exact:true})).toBeEnabled();
    await expect(page.locator(".mx-assistant-scope")).toContainText("全部投资账户");
    const retried = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
    await input.press("Enter");
    expect((await retried).postDataJSON().context).toMatchObject(weeklyContext);
  } finally {
    finishNavigation();
    release();
  }
});
test("an open Overview discovers a scheduled complex reading without a quick model or a model run", async ({page}) => {
  await page.clock.install();
  await fixtures(page);
  await page.route("**/api/backend/assistant/status", (route) => route.fulfill({
    json: { ready: true, quickReady: false, complexModel: "complex-model" },
  }));
  let reads = 0;
  await page.route("**/api/backend/assistant/roles/daily/reading", route => {
    expect(route.request().postDataJSON()).toMatchObject({latest:true,cachedOnly:true});
    reads++;
    return route.fulfill({contentType:"application/x-ndjson",body:JSON.stringify({type:"result",reading:{role:"daily",version:"revision-"+reads,asOf:"2026-01-30T20:00:00Z",lines:[line("portfolio","account","period_performance","修订 "+reads,"Revision "+reads)]}})+"\n"});
  });
  await page.goto("/");
  await expect(page.locator(".mx-digest-summary")).toHaveText("修订 1");
  await page.clock.fastForward(65_000);
  await expect(page.locator(".mx-digest-summary")).toHaveText(/修订 [2-9]/);
});
test("an undated Holdings quote discloses its missing time in the sidebar and announcement", async ({page}, info) => {
  await fixtures(page);
  await page.addInitScript(() => {
    localStorage.setItem("trading_max-locale", "en");
    localStorage.setItem("trading_max-time-zone", "Europe/London");
  });
  const balanceTime = "2026-08-01T21:15:00Z";
  const quote = {ticker:"SYN", scope:"isa", current_price:7, price_currency:"GBP", observed_at:null};
  await page.route("**/dashboard/lens/holdings-positions*", route => {
    const lens = backendFixture(new URL(route.request().url())) as DashboardLens;
    return route.fulfill({json:{...lens, brokerAsOf:balanceTime, positionAsOf:{B:null},
      holdings:[{...lens.holdings?.[0], ticker:quote.ticker, account:"B", currentPrice:quote.current_price,
        priceCurrency:quote.price_currency, quantity:10, currentValueGbp:70}],
      accounts:[{code:"B", isInvestable:true, totalValueGbp:70, asOf:balanceTime}]}});
  });
  const output = {evidence_id:"ev_quote", status:"ok", scope:"isa", sources:[{as_of:"2026-08-02T07:00:00Z"}],
    data:{items:[quote]}};
  const chunks = [{type:"start", messageId:"quote"}, {type:"start-step"},
    {type:"tool-input-available", toolCallId:"quote", toolName:"position_detail", input:{args:{scope:"isa",ticker:"SYN"}}},
    {type:"tool-output-available", toolCallId:"quote", output},
    {type:"text-start", id:"t"}, {type:"text-delta", id:"t", delta:"{{/data/items/0/current_price}} [ev_quote]\n{{insufficient-evidence}} [inference]"},
    {type:"text-end", id:"t"}, {type:"finish-step"}, {type:"finish", finishReason:"stop"}];
  await page.route("**/api/backend/assistant/chat*", route => route.fulfill({
    headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
    body:chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("") + "data: [DONE]\n\n",
  }));
  await page.goto("/holdings?account=B");
  await expect(page.locator(".mx-holding-quote-basis:visible")).toContainText("Time unavailable");
  await page.locator("[data-assistant-trigger]").click();
  const input = page.locator(".mx-assistant-composer textarea");
  await input.fill("What was the unit price of SYN?");
  await input.press("Enter");
  const expected = "SYN · ISA · Unit price £7.0000 · Time unavailable";
  await expect(page.locator(".mx-turn-assistant .mx-reading-line").first()).toContainText(expected);
  await expect(page.locator("#mx-assistant-panel [data-assistant-announcement]")).toHaveText("Response ready.");
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS, info.project.name + "-undated-quote.png")});
});

test("uncited or invented chat evidence stays out of the transcript and announcement", async ({page}) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await fixtures(page);
  const chunks = [{type:"start",messageId:"bad"}, {type:"text-start",id:"t"}, {type:"text-delta",id:"t",delta:"Invented fact.\nAnother claim [ev_missing]"}, {type:"text-end",id:"t"}, {type:"finish",finishReason:"stop"}];
  await page.route("**/api/backend/assistant/chat*", route => route.fulfill({headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},body:chunks.map(c=>"data: "+JSON.stringify(c)+"\n\n").join("")+"data: [DONE]\n\n"}));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.locator(".mx-assistant-questions button").first().click();
  const notice = "This reply could not be verified.";
  const turn = page.locator(".mx-turn-assistant");
  await expect(turn).toHaveAttribute("data-turn-status", "failed");
  await expect(turn.getByText(notice, { exact: true })).toBeVisible();
  await expect(turn.getByRole("button", { name: "Retry", exact: true })).toBeEnabled();
  await expect(page.locator("#mx-assistant-panel [data-assistant-announcement]")).toHaveText(notice);
  await expect(page.locator("#mx-assistant-panel")).not.toContainText("Invented fact");
});

test("cited money and ex-dividend dates open their published evidence", async ({page}) => {
  await fixtures(page);
  await page.route("**/api/backend/dashboard/history?**", route => {
    const url = new URL(route.request().url());
    const data = backendFixture(url) as Record<string,unknown>;
    return route.fulfill({json:{...data,runId:url.searchParams.get("runId")}});
  });
  const history = page.waitForRequest(r => r.url().includes("/dashboard/history?") && new URL(r.url()).searchParams.get("runId") === "older");
  await page.goto("/analytics?view=money&range=1W&moneyFrom=2026-01-26&moneyTo=2026-01-30&snapshotId=older&evidence=period_performance");
  expect(new URL((await history).url()).searchParams.get("range")).toBe("1W");
  await expect(page.locator(".mx-money-summary[data-assistant-evidence]")).toBeVisible();
  await page.goto("/research?ticker=SYNT&view=overview&event=exDividend&date=2026-11-28&evidence=read_research_lens");
  await expect(page.locator("[data-reading-event]")).toContainText("引用的数据版本或事件暂不可用");
});

test("keyboard navigation scrolls the focused History row into view", async ({page, isMobile}, info) => {
  if (!isMobile) await page.setViewportSize({width:1100, height:900});
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  const rows = Array.from({length:48}, (_, i) => ({id:i.toString(16).padStart(32, "0"), title:"Synthetic " + (i + 1)}));
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json:rows}));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.getByRole("dialog", {name:ASSISTANT_NAME});
  await panel.getByRole("button", {name:"Conversation history"}).click();
  const back = panel.getByRole("button", {name:"Back to conversation"});
  await expect(back).toBeFocused();
  const last = panel.getByRole("button", {name:"Delete conversation · Synthetic 48"});
  await expect(last).toBeAttached();
  await expect(last).not.toBeInViewport();
  await page.keyboard.press("Shift+Tab");
  await expect(last).toBeFocused();
  await expect(last).toBeInViewport();
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS, info.project.name+"-history-last-focused.png")});
  await page.keyboard.press("Tab");
  await expect(back).toBeFocused();
  await expect(back).toBeInViewport();
});

test("keyboard Back from History restores focus inside the tablet sidebar", async ({page}, info) => {
  await page.setViewportSize({width:1000,height:800});
  await fixtures(page);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const history = page.getByRole("button",{name:"历史对话"});
  await history.focus();
  await page.keyboard.press("Enter");
  await expect(page.getByRole("button",{name:"返回对话"})).toBeFocused();
  await page.keyboard.press("Enter");
  await expect(history).toBeFocused();
  if (info.project.name === "desktop" && process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,"history-back-focus.png")});
});
test("neither chat nor its live region repeats a false amount with a genuine citation", async ({page}, info) => {
  await fixtures(page);
  const chunks = [{type:"start",messageId:"wrong"}, {type:"start-step"},
    {type:"tool-input-available",toolCallId:"p",toolName:"period_performance",input:{args:{scope:"broker_total",range:"1W"}}},
    {type:"tool-output-available",toolCallId:"p",output:{evidence_id:"ev_period",status:"partial",data:{period_pnl_gbp:21.5,currency:"GBP",coverage:"partial"}}},
    {type:"text-start",id:"t"},{type:"text-delta",id:"t",delta:"Net P&L was £9,999,999 with complete coverage [ev_period]\n{{other-drivers}} [inference]"},
    {type:"text-end",id:"t"},{type:"finish-step"},{type:"finish",finishReason:"stop"}];
  await page.route("**/api/backend/assistant/chat*", route => route.fulfill({headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
    body:chunks.map(c=>"data: "+JSON.stringify(c)+"\n\n").join("")+"data: [DONE]\n\n"}));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.locator(".mx-assistant-questions button").first().click();
  await expect(page.locator(".mx-turn-assistant")).toContainText("无法核实");
  await expect(page.locator("#mx-assistant-panel")).not.toContainText("9,999,999");
  await expect(page.locator("#mx-assistant-panel [data-assistant-announcement]")).toHaveText("无法核实这次回复。");
  if (info.project.name === "desktop" && process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,"false-figure-withheld.png")});
});

for (const locale of ["zh", "en"] as const) {
  test("freshness replies name the cited datasets in " + locale, async ({page}, info) => {
    await page.addInitScript(lang => localStorage.setItem("trading_max-locale", lang), locale);
    await fixtures(page);
    const chunks = [
      {type:"start", messageId:"freshness"}, {type:"start-step"},
      {type:"tool-input-available", toolCallId:"f", toolName:"data_freshness", input:{args:{domain:"research", scope:"invest", ticker:"SYNT"}}},
      {type:"tool-output-available", toolCallId:"f", output:{evidence_id:"ev_fresh", status:"ok", scope:"invest", data:{
        ticker:"SYNT", items:[{dataset:"technical", state:"stale", as_of:"2026-11-01"}, {dataset:"earnings", state:"missing", as_of:null}],
      }}},
      {type:"text-start", id:"t"}, {type:"text-delta", id:"t", delta:"{{/data/items/0/state}} [ev_fresh]\n{{/data/items/1/state}} [ev_fresh]"},
      {type:"text-end", id:"t"}, {type:"finish-step"}, {type:"finish", finishReason:"stop"},
    ];
    await page.route("**/api/backend/assistant/chat*", route => route.fulfill({
      headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
      body:chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("") + "data: [DONE]\n\n",
    }));
    await page.goto("/");
    await page.locator("[data-assistant-trigger]").click();
    const input = page.locator(".mx-assistant-composer textarea");
    await input.fill(locale === "zh" ? "SYNT 的哪些数据需要更新？" : "Which SYNT datasets need an update?");
    await page.getByRole("button", {name:locale === "zh" ? "发送" : "Send", exact:true}).click();
    const rows = page.locator(".mx-turn-assistant .mx-reading-line");
    await expect(rows.nth(0)).toContainText(locale === "zh" ? "技术指标 · 已过时" : "Technical data · Stale");
    await expect(rows.nth(1)).toContainText(locale === "zh" ? "业绩数据 · 缺失" : "Earnings data · Missing");
    await expect(page.locator("#mx-assistant-panel [data-assistant-announcement]")).toHaveText(locale === "zh" ? "回复已就绪。" : "Response ready.");
    if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS, info.project.name+"-"+locale+"-freshness.png")});
  });
}

test("a saved benchmark citation focuses its chart or its unavailable state", async ({page}, info) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
  await fixtures(page);
  const dates = ["2026-02-02", "2026-02-03"];
  let expired = false;
  await page.route("**/api/backend/dashboard/lens/analytics?**", route => {
    const historical = new URL(route.request().url()).searchParams.get("runId") === "old-brief";
    if (historical && expired) return route.fulfill({status:404,json:{detail:"snapshot not found"}});
    const nav = dates.map((date, i) => ({date,isa:100,isaTwr:i * (historical ? 0.02 : 0.09)}));
    const prices = dates.map((date, i) => ({date,close:100 + i * (historical ? 1 : 3)}));
    return route.fulfill({json:{runId: historical ? "old-brief" : "new-brief", nav, benchmarkSeries:{VOO:prices}}});
  });
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json:[{id:"old",title:"Saved benchmark"}]}));
  await page.route("**/api/backend/assistant/conversations/old", route => route.fulfill({json:{id:"old",messages:[
    {id:"user",role:"user",parts:[{type:"text",text:"Compare this period"}]},
    {id:"saved",role:"assistant",parts:[
      {type:"dynamic-tool",toolName:"compare_benchmarks",toolCallId:"c",state:"output-available",input:{},
       output:{status:"ok",scope:"isa",snapshot_id:"old-brief",evidence_id:"ev_old",
          bound_arguments:{scope:"isa",benchmark:"VOO",range:"1W",snapshotId:"old-brief"},
          data:{start:dates[0],end:dates[1],portfolio_twr_fraction:0.02}}},
      {type:"text",text:"{{/data/portfolio_twr_fraction}} [ev_old]\n{{other-drivers}} [inference]"}]},
  ]}}));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button",{name:"Conversation history"}).click();
  await page.getByRole("button",{name:"Saved benchmark",exact:true}).click();
  await expect(page.locator(".mx-turn-assistant")).toContainText("2.00%");
  await (await previewCitation(page, page.locator(".mx-turn-assistant").getByRole("button",{name:/^Market /}))).click();
  await expect(page.locator(".mx-performance-chart h2").first()).toBeFocused();
  const result = page.locator(".mx-return-reading");
  await expect(result).toContainText("+2.00%");
  await expect(result).toContainText("+1.00%");
  await result.scrollIntoViewIfNeeded();
  const shots = process.env.ASSISTANT_SCREENSHOTS;
  if (shots) await page.screenshot({path:join(shots,info.project.name+"-reopened-benchmark.png")});
  expired = true;
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button",{name:"Conversation history"}).click();
  await page.getByRole("button",{name:"Saved benchmark",exact:true}).click();
  await (await previewCitation(page, page.locator(".mx-turn-assistant").getByRole("button",{name:/^Market /}))).click();
  const error = page.locator(".mx-performance-chart .mx-retry-reading").filter({hasText:"Cited publication unavailable"});
  await expect(error).toBeVisible();
  await expect(error.locator("..")).toBeFocused({timeout:3000});
  await page.keyboard.press("Tab");
  await expect(error.getByRole("button", {name:"Retry: Cited publication unavailable"})).toBeFocused();
  await expect(result).toHaveCount(0);
  if (shots) await page.screenshot({path:join(shots,info.project.name+"-expired-benchmark.png")});
});

test("a saved TWR citation keeps its return and dates when the benchmark starts late", async ({page}) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await fixtures(page);
  const dates = ["2026-01-02", "2026-01-05", "2026-01-07"];
  const snapshotId = "saved-twr";
  const nav = dates.map((date, index) => ({ date, isa: 100, isaTwr: [0, 0.1, 0.21][index] }));
  await page.route("**/api/backend/dashboard/lens/analytics?**", route => {
    const requestedId = new URL(route.request().url()).searchParams.get("runId");
    return route.fulfill({ json: {
      runId: requestedId ?? "live-twr", nav,
      benchmarkSeries: { VOO: [{ date: dates[1], close: 100 }, { date: dates[2], close: 105 }] },
    } });
  });
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({ json: [{ id: "old", title: "Saved TWR" }] }));
  await page.route("**/api/backend/assistant/conversations/old", route => route.fulfill({ json: { id: "old", messages: [
    { id: "user", role: "user", parts: [{ type: "text", text: "How did my ISA do?" }] },
    { id: "saved", role: "assistant", parts: [{ type: "data-maxai-block", data: {
      attempt_id: "att_saved", block_id: "blk_twr", seq: 1, text: "Your ISA returned 21.00%.",
      citations: [{
        source: "account", tool: "period_performance", evidenceId: "ev_twr",
        arguments: { snapshotId, scope: "isa", range: "1W", start: dates[0], end: dates[2], field: "/data/twr/fraction" },
      }],
    } }] },
  ] } }));

  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button", { name: "Conversation history" }).click();
  await page.getByRole("button", { name: "Saved TWR", exact: true }).click();
  const citation = page.locator(".mx-turn-assistant").getByRole("button", { name: /^Account / });
  await (await previewCitation(page, citation)).click();
  await expect(page).toHaveURL(/snapshotId=saved-twr/);
  const chart = page.locator(".mx-performance-chart");
  await expect(chart.getByText("2 Jan – 7 Jan", { exact: true })).toBeVisible();
  await expect(chart.locator(".mx-return-reading")).toContainText("+21.00%");
  await expect(chart.getByText("Selected benchmark is missing prices in the cited period", { exact: true })).toBeVisible();
  const comparison = chart.getByRole("table", { name: "Return and drawdown comparison" });
  await expect(comparison.getByRole("row", { name: /Portfolio TWR.*21.00%/ })).toBeVisible();
  await expect(comparison.getByRole("row", { name: /VOO/ })).toHaveCount(0);
});

test("earnings citations reopen the exact retained row and disclose expiry", async ({page}, info) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
  let expired = false;
  await page.route("**/api/backend/publications/saved/events/upcoming?**", route => route.fulfill(expired
    ? {status:404,json:{detail:"snapshot not found"}} : {json:{
      kind:"earnings",evidence_id:"ev_window",ticker:"SYNT",date:"2026-02-04",end_date:"2026-02-06",title_en:"Estimated earnings",publisher:"Fixture",
    }}));
  await page.goto("/");
  await page.locator(".mx-digest-toggle").click();
  const link = await previewCitation(page, page.locator(".mx-digest").getByRole("button",{name:/^Financials /}).first());
  await expect(link).toHaveAttribute("href", /snapshotId=saved/);
  await link.click();
  const target = page.locator("[data-reading-event]");
  await expect(target).toContainText("2026-02-04 – 2026-02-06");
  await page.locator("[data-assistant-trigger]").click();
  await expect(page.locator(".mx-assistant-scope")).toContainText("SYNT · Estimates · Earnings");
  const composer = page.getByRole("textbox", {name:"Message"});
  await composer.fill("How should I read this release?");
  const submitted = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await submitted).postDataJSON().context).toMatchObject({
    page:"research", ticker:"SYNT", lens:"analyst", snapshotId:"saved",
    observation:{kind:"earnings", evidenceId:"ev_window", date:"2026-02-04", end:"2026-02-06"},
  });
  const shots = process.env.ASSISTANT_SCREENSHOTS;
  if (shots) await page.screenshot({path:join(shots,info.project.name+"-retained-earnings.png")});
  expired = true;
  await page.reload();
  await expect(target).toContainText("Cited publication or event unavailable");
  if (shots) await page.screenshot({path:join(shots,info.project.name+"-expired-earnings.png")});
});

test("disabled Overview matches main's cold request and script counts", async ({browser}, info) => {
  const main = process.env.PLAYWRIGHT_MAIN_BASE_URL;
  test.skip(!main, "Supply the matching main build for the cold-load comparison.");
  async function cold(origin: string, hint: boolean) {
    const page = await browser.newPage({viewport:info.project.use.viewport, serviceWorkers:"block"});
    const requests: string[] = [], scripts: string[] = [];
    const sizes: Promise<number>[] = [];
    await fixtures(page, false);
    page.on("request", request => {
      const {pathname} = new URL(request.url());
      if (pathname.startsWith("/api/")) requests.push(pathname);
    });
    page.on("response", response => {
      if (response.ok() && response.request().resourceType() === "script") {
        scripts.push(new URL(response.url()).pathname);
        sizes.push(response.body().then(body => body.length));
      }
    });
    await page.goto(origin);
    await expect(page.locator(".mx-overview-totals")).toBeVisible();
    await page.waitForLoadState("networkidle");
    const coldScripts = scripts.length;
    if (hint) {
      await page.locator("[data-assistant-trigger]").click();
      await expect(page.locator("#mx-assistant-panel a")).toBeVisible();
      await page.waitForLoadState("networkidle");
      expect.soft(scripts.slice(coldScripts), "scripts downloaded by the Settings hint").toEqual([]);
    }
    const scriptBytes = (await Promise.all(sizes)).reduce((total,n) => total+n,0);
    await page.close();
    return {requests:requests.sort(), scripts:coldScripts, scriptBytes};
  }
  const baseline = await cold(main!, false);
  const actual = await cold(process.env.PLAYWRIGHT_BASE_URL!, true);
  await info.attach("cold-load-counts",{body:JSON.stringify({baseline,actual}),contentType:"application/json"});
  expect(actual.requests.filter(path => path.startsWith("/api/backend/assistant/"))).toEqual([]);
  expect.soft(actual.requests).toEqual(baseline.requests);
  expect(actual.scripts).toBeLessThanOrEqual(baseline.scripts);
});

test("a calendar follow-up cites its Tokyo release and the published earnings row", async ({page}, info) => {
  await fixtures(page);
  await page.addInitScript(() => {
    localStorage.setItem("trading_max-locale","en");
    localStorage.setItem("trading_max-time-zone","Asia/Tokyo");
  });
  const eventRows = [
    {kind:"macro",evidence_id:"ev_prices",title_en:"Consumer prices",status:"cancelled",date:"2026-02-03",instant:"2026-02-03T23:30:00Z",source_url:"https://example.org/calendar"},
    {kind:"macro",evidence_id:"ev_range",title_en:"GDP",status:"provisional",date:"2026-03",end_date:"2026-04",source_url:"https://example.org/gdp"},
    {kind:"earnings",ticker:"SYNT",evidence_id:"ev_report",research_event_id:"report-1",title_en:"Earnings",date:"2026-02-04"},
  ];
  const chunks = [{type:"start",messageId:"calendar"},{type:"start-step"},
    {type:"tool-input-available",toolCallId:"cal",toolName:"upcoming_events",input:{}},
    {type:"tool-output-available",toolCallId:"cal",output:{evidence_id:"ev_results",snapshot_id:"saved",status:"ok",data:{items:eventRows}}},
    {type:"text-start",id:"t"},{type:"text-delta",id:"t",delta:"{{/data/items/0/date}} [ev_results]\n{{/data/items/1/date}} [ev_results]\n{{/data/items/2/date}} [ev_results]"},
    {type:"text-end",id:"t"},{type:"finish-step"},{type:"finish",finishReason:"stop"}];
  await page.route("**/api/backend/assistant/chat*", route => route.fulfill({
    headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
    body:chunks.map(c => "data: "+JSON.stringify(c)+"\n\n").join("")+"data: [DONE]\n\n",
  }));
  await page.goto("/");
  const digest = page.locator(".mx-digest");
  await digest.getByRole("button",{name:"Weekly"}).click();
  await digest.locator(".mx-digest-toggle").click();
  await expect(digest).toContainText(/4 Feb 2026.*08:30/);
  const shots = process.env.ASSISTANT_SCREENSHOTS;
  if (shots) {
    await digest.evaluate(el => el.scrollIntoView({block:"center",behavior:"instant"}));
    await expect(digest.getByText("Coming up", {exact:true})).toBeInViewport();
    await page.screenshot({path:join(shots,info.project.name+"-weekly-calendar.png")});
  }
  await page.locator("[data-assistant-trigger]").click();
  const input = page.locator(".mx-assistant-composer textarea");
  await input.fill("Which release and earnings date are coming up?");
  await input.press("Enter");
  const reply = page.locator(".mx-turn-assistant");
  await expect(reply).toContainText(/Consumer prices \(cancelled\).*4 Feb 2026.*08:30/);
  await expect(reply).toContainText("GDP (provisional) · 2026-03 – 2026-04");
  await expect(await previewCitation(page, reply.getByRole("button",{name:/^Calendar /}).first())).toHaveAttribute("href","https://example.org/calendar");
  await dismissCitation(page);
  await expect(await previewCitation(page, reply.getByRole("button",{name:/^Financials /}))).toHaveAttribute("href",/snapshotId=saved.*calendarEventId=ev_report/);
  await dismissCitation(page);
  if (shots) await page.screenshot({path:join(shots,info.project.name+"-calendar-followup.png")});
});

test("opening a stale session rechecks consent before exposing saved History", async ({page}) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
  await page.clock.setFixedTime(new Date("2026-03-01T12:00:00Z"));
  await fixtures(page);
  let ready = true, checks = 0, historyReads = 0;
  await page.route("**/api/backend/assistant/status", route => {
    checks++;
    return route.fulfill({json:{ready,code:ready ? null : "assistant_disabled"}});
  });
  await page.route("**/api/backend/assistant/conversations", route => {
    historyReads++;
    return route.fulfill({json:[]});
  });
  await page.goto("/");
  await expect(page.locator(".mx-digest")).toBeVisible();
  ready = false;
  await page.clock.setFixedTime(new Date("2026-03-01T12:06:00Z"));
  await page.locator("[data-assistant-trigger]").click();
  await expect(page.locator("#mx-assistant-panel")).toContainText("Enable MaxAI", {timeout:3000});
  await expect(page.getByRole("button",{name:"Conversation history"})).toHaveCount(0);
  await expect(page.locator(".mx-assistant-composer")).toHaveCount(0);
  expect(checks).toBeGreaterThan(1);
  expect(historyReads).toBe(0);
});

test("cross-tab withdrawal suspends cached readings and History while the profile refresh is held", async ({page,context}, info) => {
  await context.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
  await fixtures(page);
  let enabled = true;
  const { promise: profileWait, resolve: releaseProfile } = Promise.withResolvers<void>();
  const assistantRequests: string[] = [];
  page.on("request", request => {
    const path = new URL(request.url()).pathname;
    if (!enabled && path.startsWith("/api/backend/assistant/")) assistantRequests.push(path);
  });
  const settings = {enabled:true,visible:true,revision:1,route:"openai/model-a",acceptedConsentRevision:2,consentRevision:2,acceptedDestination:"https://example.org/v1",
    acceptedAt:"2026-01-01",backgroundBriefsEnabled:false,shareValuationAssumptions:false,providers:[],integrations:[]};
  await page.route("**/api/backend/profile", async route => {
    if (!enabled) await profileWait;
    await route.fulfill({json:{accountLabels:{},assistantVisible:true,assistantEnabled:enabled}});
  });
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json:[{id:"saved",title:"Saved weekly follow-up"}]}));
  await page.route("**/api/backend/assistant/status", route => route.fulfill({json:{ready:enabled,code:enabled ? null : "assistant_disabled"}}));
  await page.goto("/");
  const digest = page.locator(".mx-digest");
  await expect(digest).toContainText("Period net P&L was £18.40.");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button",{name:"Conversation history"}).click();
  const panel = page.locator("#mx-assistant-panel");
  const saved = panel.getByRole("button", {name:"Saved weekly follow-up", exact:true});
  const close = panel.getByRole("button", {name:"Close sidebar"});
  await expect(saved).toBeVisible();
  await saved.focus();
  const other = await context.newPage();
  await fixtures(other);
  await other.route("**/api/backend/settings/assistant", route => {
    if (route.request().method() === "PUT") {
      enabled = false;
      return route.fulfill({json:{...settings,enabled:false,revision:2,acceptedConsentRevision:null,acceptedAt:null}});
    }
    return route.fulfill({json:settings});
  });
  await other.goto("/settings?tab=assistant");
  const refreshing = page.waitForRequest(request => !enabled && new URL(request.url()).pathname === "/api/backend/profile");
  try {
    await other.getByRole("button",{name:"Withdraw consent"}).click();
    await refreshing;
    await page.bringToFront();
    await expect.soft(assistantRequests, "assistant requests before profile confirmation").toEqual([]);
    await expect(panel.getByText("Checking connection…")).toBeVisible({timeout:1500});
    await expect(digest).toHaveCount(0);
    await expect(saved).toBeHidden();
    await expect(close).toBeFocused();
    const modal = await panel.getAttribute("role") === "dialog";
    await page.keyboard.press("Tab");
    const skip = page.getByRole("link", {name:"Skip to content"});
    if (modal) await expect(close).toBeFocused();
    else {
      await expect(panel.locator(":focus")).toHaveCount(0);
      await skip.focus();
      await expect(skip).toBeFocused();
    }
    expect(assistantRequests).toEqual([]);

    releaseProfile();
    await expect(panel.getByRole("link", {name:"Open Settings"})).toBeVisible();
    await expect(modal ? close : skip).toBeFocused();
    await expect(digest).toHaveCount(0);
    await expect(panel.getByText("Saved weekly follow-up")).toHaveCount(0);
    expect(assistantRequests).toEqual([]);
    if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-withdrawn-consent.png")});
  } finally {
    releaseProfile();
    await other.close();
  }
});

for (const recovery of ["automatic retry", "focus after retry exhaustion"] as const) test(
  "a newer consent signal keeps the draft private until profile recovery: " + recovery, async ({page,context}, info) => {
  await fixtures(page);
  await page.addInitScript(() => {
    localStorage.setItem("trading_max-locale","en");
    const fetch = window.fetch.bind(window);
    window.fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), location.href);
      const stream = url.pathname.endsWith("/assistant/chat") ? "chat" :
        url.pathname.endsWith("/roles/weekly/reading") ? "reading" : null;
      if (stream) (init?.signal ?? (input instanceof Request ? input.signal : null))?.addEventListener("abort", () => {
        document.documentElement.setAttribute("data-aborted-" + stream, "");
      }, {once:true});
      return fetch(input, init);
    };
  });
  let changed = false;
  const requests: string[] = [];
  page.on("request", req => {
    const path = new URL(req.url()).pathname;
    if (changed && path.startsWith("/api/backend/assistant/")) requests.push(path);
  });
  const profiles: ((status:number) => void)[] = [];
  await page.route("**/api/backend/profile", async route => {
    const status = changed ? await new Promise<number>(resolve => profiles.push(resolve)) : 200;
    await route.fulfill({status, json:{accountLabels:{},assistantVisible:true,assistantEnabled:true}});
  });
  const { promise: hold, resolve: releaseStreams } = Promise.withResolvers<void>();
  await page.route(/\/assistant\/(chat\?|roles\/weekly\/reading)/, async route => {
    await hold;
    await route.abort().catch(() => {});
  });
  await page.goto("/");
  const reading = page.waitForRequest(req => req.url().endsWith("/roles/weekly/reading"));
  await page.getByRole("button", {name:"Weekly", exact:true}).click();
  await reading;
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const draft = panel.getByRole("textbox", {name:"Message"});
  await draft.fill("Start the chat");
  const chat = page.waitForRequest(req => new URL(req.url()).pathname.endsWith("/assistant/chat"));
  await draft.press("Enter");
  await chat;
  await draft.fill("Keep this unsent question");
  const other = await context.newPage();
  await other.goto("/favicon.ico");
  const signal = (revision:string) => other.evaluate(value => localStorage.setItem("trading_max-assistant-settings-revision",value),revision);
  try {
    changed = true;
    await signal("first");
    await expect.poll(() => profiles.length).toBe(1);
    for (const stream of ["chat","reading"]) await expect(page.locator("html")).toHaveAttribute("data-aborted-" + stream, "");
    await expect(panel.getByText("Checking connection…")).toBeVisible();
    await expect(page.locator(".mx-digest")).toHaveCount(0);
    await signal("second");
    await expect.poll(() => profiles.length).toBe(2);
    profiles[0](200);
    await page.bringToFront();
    profiles[1](503);
    await expect.poll(() => profiles.length).toBe(3);
    await expect(draft).toBeHidden();
    const form = panel.locator("form.mx-assistant-composer");
    await form.evaluate(form => (form as HTMLFormElement).requestSubmit());
    expect(requests).toEqual([]);
    if (recovery === "focus after retry exhaustion") {
      profiles[2](503);
      const retry = panel.getByRole("button", {name:"Retry", exact:true});
      await expect(retry).toBeVisible();
      await expect(draft).toBeHidden();
      await form.evaluate(form => (form as HTMLFormElement).requestSubmit());
      await retry.click();
      await expect.poll(() => profiles.length).toBe(4);
      expect(requests).toEqual([]);
      profiles[3](200);
    } else {
      profiles[2](200);
    }
    await expect(draft).toHaveValue("Keep this unsent question");
    await expect(draft).toBeFocused();
    await page.keyboard.type(" for later");
    await expect(draft).toHaveValue("Keep this unsent question for later");
    expect(requests[0]).toBe("/api/backend/assistant/status");
    const shots = process.env.ASSISTANT_SCREENSHOTS;
    if (shots && recovery === "automatic retry") await page.screenshot({path:join(shots,info.project.name+"-profile-retry-draft.png")});
  } finally {
    releaseStreams();
    for (const resolve of profiles) resolve(200);
    await other.close();
  }
});

test("narrowing the workspace moves outside focus into the assistant dialog", async ({page}, info) => {
  await page.setViewportSize({width:1440, height:900});
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel.getByRole("textbox", {name:"Message"})).toBeFocused();
  const skip = page.getByRole("link", {name:"Skip to content"});
  await skip.focus();
  await expect(skip).toBeFocused();

  await page.setViewportSize({width:1100, height:900});
  await expect(panel).toHaveRole("dialog");
  await expect(panel).toHaveAttribute("aria-modal", "true");
  await expect(panel.locator(":focus")).toHaveCount(1);
  await expect(page.locator(".mx-skip")).toHaveJSProperty("inert", true);
  await page.keyboard.press("Tab");
  await expect(panel.locator(":focus")).toHaveCount(1);
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-focus-after-narrowing.png")});
});

for (const transition of ["reopening", "delayed overlay activation"] as const) {
  test("typing continues in the draft after " + transition, async ({page}, info) => {
    await fixtures(page);
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.clock.setFixedTime(new Date("2026-03-01T12:00:00Z"));
    if (transition === "delayed overlay activation") await page.setViewportSize({width:1440, height:900});
    await page.goto("/");
    await expect(page.locator(".mx-digest")).toBeVisible();
    await page.locator("[data-assistant-trigger]").click();
    const panel = page.locator("#mx-assistant-panel");
    const draft = panel.getByRole("textbox", {name:"Message"});
    if (info.project.name === "mobile" && transition === "reopening") {
      await expect(panel.getByRole("button", {name:"Close sidebar"})).toBeFocused();
      await draft.focus();
    }
    await expect(draft).toBeFocused();
    await page.keyboard.type("First");
    await expect(draft).toHaveValue("First");
    if (transition === "reopening") {
      await panel.getByRole("button", {name:"Close sidebar"}).click();
      await expect(page.locator("[data-assistant-trigger]")).toBeFocused();
      await assistantShortcut(page);
      await expect(draft).toBeVisible();
    } else {
      await page.setViewportSize(info.project.name === "mobile" ? {width:390,height:844} : {width:1100,height:900});
      await expect(panel).toHaveRole("dialog");
    }
    await page.evaluate(() => new Promise<void>(resolve => requestAnimationFrame(() => setTimeout(resolve, 0))));
    await page.keyboard.type(" and second");
    await expect(draft).toHaveValue("First and second");
    const shots = process.env.ASSISTANT_SCREENSHOTS;
    if (shots) await page.screenshot({path:join(shots, info.project.name + "-" + transition.replaceAll(" ", "-") + ".png")});
    if (transition === "delayed overlay activation") {
      await page.keyboard.press("Tab");
      await expect(panel.getByRole("button", {name:"Holdings", exact:true})).toBeFocused();
      await page.keyboard.press("Tab");
      await expect(panel.getByRole("button", {name:"Send"})).toBeFocused();
      await page.keyboard.press("Tab");
      await expect(panel.getByRole("button", {name:"New conversation"})).toBeFocused();
      await page.keyboard.press("Shift+Tab");
      await expect(panel.getByRole("button", {name:"Send"})).toBeFocused();
    }
  });
}

function simulateKeyboard(page: Page, height: number, offsetTop: number, scale = 1, event = "resize") {
  return page.evaluate(([height, offsetTop, scale, event]) => {
    const viewport = window.visualViewport!;
    for (const [key, value] of Object.entries({height, offsetTop, scale})) {
      Object.defineProperty(viewport, key, {configurable:true, get:() => value});
    }
    viewport.dispatchEvent(new Event(event));
  }, [height, offsetTop, scale, event] as const);
}

test("the phone sheet stays within the visible area above the on-screen keyboard", async ({page}, info) => {
  test.skip(info.project.name !== "mobile", "Only phones dock MaxAI as a full-screen sheet.");
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto("/");
  await expect(page.locator(".mx-digest")).toBeVisible();
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const close = panel.getByRole("button", {name:"Close sidebar"});
  const composer = panel.locator(".mx-assistant-composer");
  const fill = page.locator(".mx-assistant-keyboard-fill");
  await panel.getByRole("textbox", {name:"Message"}).focus();
  const full = await page.evaluate(() => innerHeight);
  await simulateKeyboard(page, full - 300, 120);
  await expect(panel).toHaveCSS("top", "120px");
  await expect(panel).toHaveCSS("height", `${full - 300}px`);
  await expect(panel).toHaveCSS("padding-bottom", "0px");
  await expect(fill).toHaveCSS("top", `${full - 180}px`);
  await expect(fill).toHaveCSS("height", "300px");
  const visible = {top:120, bottom:full - 180};
  expect((await close.boundingBox())!.y).toBeGreaterThanOrEqual(visible.top);
  const box = (await composer.boundingBox())!;
  expect(box.y + box.height).toBeLessThanOrEqual(visible.bottom);
  expect(box.y + box.height).toBeGreaterThan(visible.bottom - 40);

  await simulateKeyboard(page, full - 300, 0, 1, "scroll");
  await expect(panel).toHaveCSS("top", "0px");
  await expect(fill).toHaveCSS("top", `${full - 300}px`);
  await simulateKeyboard(page, 100, 0);
  await expect(panel).toHaveCSS("height", "100px");
  await expect(fill).toHaveCSS("top", "100px");
  await expect(fill).toHaveCSS("height", `${full - 100}px`);
  await simulateKeyboard(page, full, 0);
  await expect(panel).toHaveCSS("height", `${full}px`);
  await expect(panel).not.toHaveAttribute("data-keyboard");
  await expect(fill).toBeHidden();
  await simulateKeyboard(page, full / 2, 40, 2);
  await expect(panel).toHaveCSS("top", "0px");
  await expect(panel).toHaveCSS("height", `${full}px`);
  await expect(fill).toBeHidden();
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS, info.project.name + "-keyboard.png")});
});

test("the landscape keyboard leaves the MaxAI message and Send button fully visible", async ({page, browserName, isMobile}) => {
  test.skip(browserName !== "webkit" || !isMobile, "The dock follows the visual viewport on iPhones.");
  const landscape = {width:844, height:390};
  await page.setViewportSize(landscape);
  await page.emulateMedia({reducedMotion:"reduce"});
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.getByRole("dialog", {name:ASSISTANT_NAME});
  const draft = panel.getByRole("textbox", {name:"Message"});
  const send = panel.getByRole("button", {name:"Send"});
  const close = panel.getByRole("button", {name:"Close sidebar"});
  const scope = panel.locator(".mx-assistant-scope");
  await expect(close).toBeVisible();
  await draft.fill("Check this holding");
  await expect(send).toBeEnabled();

  const height = 150;
  const offsetTop = 80;
  await simulateKeyboard(page, height, offsetTop);
  await expect(panel).toHaveCSS("height", `${height}px`);
  await expect(draft).toBeFocused();
  const expectComposerVisible = async (visibleHeight: number, ...actions: Locator[]) => {
    for (const control of [scope, draft, send, ...actions]) {
      const box = (await control.boundingBox())!;
      expect.soft(box.x).toBeGreaterThanOrEqual(0);
      expect.soft(box.x + box.width).toBeLessThanOrEqual(landscape.width);
      expect.soft(box.y).toBeGreaterThanOrEqual(offsetTop);
      expect.soft(box.y + box.height).toBeLessThanOrEqual(offsetTop + visibleHeight);
    }
  };
  await expectComposerVisible(height);
  await expect(close).toBeHidden();
  const multiline = "First line\nSecond line\nThird line\nFourth line";
  await draft.fill(multiline);
  await expectComposerVisible(height);

  await simulateKeyboard(page, 300, 20);
  await expect(panel).toHaveAttribute("data-keyboard", "");
  await expect(close).toBeVisible();

  await simulateKeyboard(page, landscape.height - 1, 0);
  await expect(close).toBeVisible();
  await expect(panel).not.toHaveAttribute("data-keyboard");

  await draft.press("Enter");
  await expect(panel.locator('[data-turn-status="completed"]')).toBeVisible();
  const original = "Keep this unsent draft";
  await draft.fill(original);
  await close.click();
  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  await digest.locator(".mx-reading-actions button").first().click();
  const restore = panel.getByRole("button", {name:"Restore previous draft"});
  await expect(restore).toBeVisible();
  await panel.getByRole("button", {name:"Edit prompt"}).click();
  const cancel = panel.getByRole("button", {name:"Cancel edit"});
  await expect(cancel).toBeVisible();
  await expect(draft).toHaveValue(multiline);
  for (const visibleHeight of [249, 250, 300]) {
    await simulateKeyboard(page, visibleHeight, offsetTop);
    await expect(panel).toHaveCSS("height", `${visibleHeight}px`);
    await expect.soft(close).toBeVisible({visible:visibleHeight === 300, timeout:1_500});
    await expectComposerVisible(visibleHeight, restore, cancel);
  }
  await simulateKeyboard(page, 249, offsetTop);
  await draft.fill("Short edit");
  await expect(close).toBeVisible();
  await draft.fill(multiline);
  await expect(close).toBeHidden();

  await simulateKeyboard(page, height, offsetTop);
  await expect(panel).toHaveCSS("height", `${height}px`);
  await expectComposerVisible(height, restore, cancel);
  await restore.click();
  await expect(draft).toHaveValue(original);
  await expect(cancel).toBeHidden();
  await expectComposerVisible(height, restore);

  await simulateKeyboard(page, landscape.height, 0);
  await expect(panel).not.toHaveAttribute("data-keyboard");
  await expect(close).toBeVisible();

  await page.setViewportSize({width:390, height:844});
  await simulateKeyboard(page, 844, 0);
  const heading = panel.locator(".mx-assistant-heading");
  const composer = panel.locator(".mx-assistant-composer");
  const portraitGeometry = () => Promise.all([heading, composer, scope, draft, send].map(async control => {
    const {height, width} = (await control.boundingBox())!;
    return {height, width};
  }));
  const portrait = await portraitGeometry();
  await simulateKeyboard(page, 544, 120);
  await expect(panel).toHaveCSS("height", "544px");
  await expect(close).toBeVisible();
  expect(await portraitGeometry()).toEqual(portrait);
});

test("print hides an open MaxAI panel and restores its screen layout and draft", async ({page, isMobile}) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  if (isMobile) await page.setViewportSize({width:390, height:844});
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const draft = panel.getByRole("textbox", {name:"Message"});
  const surfaces = [panel];
  await draft.fill("Keep this draft through print");
  if (isMobile) {
    await simulateKeyboard(page, 544, 120);
    surfaces.push(page.locator(".mx-assistant-backdrop"), page.locator(".mx-assistant-keyboard-fill"));
  }
  for (const surface of surfaces) await expect(surface).toBeVisible();
  const main = page.locator("#main-content");
  const screenWidth = (await main.boundingBox())!.width;

  await page.emulateMedia({media:"print"});
  for (const surface of surfaces) await expect(surface).toBeHidden();
  expect((await main.boundingBox())!.width).toBe((await page.locator(".mx-app").boundingBox())!.width);

  await page.emulateMedia({media:"screen"});
  for (const surface of surfaces) await expect(surface).toBeVisible();
  await expect(draft).toHaveValue("Keep this draft through print");
  expect((await main.boundingBox())!.width).toBe(screenWidth);
});

test("phone readings preserve their type sizes at a 125% root font", async ({page}, info) => {
  test.skip(info.project.name !== "mobile", "This checks the phone typography at 390px.");
  await page.setViewportSize({width:390,height:844});
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await fixtures(page);
  await page.goto("/");
  const root = page.locator("html");
  await root.evaluate(node => { node.style.fontSize = "125%"; });
  await expect(root).toHaveCSS("font-size", "20px");

  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  await expect(digest.locator(".mx-digest-head")).toHaveCSS("font-size", "15px");
  await expect(digest.locator(".mx-reading-line").first()).toHaveCSS("font-size", "14px");
  const citation = digest.locator("button.mx-reading-source").first();
  await expect(citation).toHaveCSS("font-size", "15px");
  await expect(citation).toHaveCSS("min-height", "44px");

  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel).toHaveCSS("font-size", "14px");
  await expect(panel.locator(".mx-assistant-heading strong")).toHaveCSS("font-size", "16px");
  await expect(panel.locator(".mx-assistant-opening .mx-reading-line").first()).toHaveCSS("margin-block-end", "0px");
  await expect(panel.locator(".mx-assistant-questions button").first()).toHaveCSS("min-height", "44px");
  const message = panel.getByRole("textbox", {name:"Message"});
  await expect(message).toHaveCSS("font-size", "16px");
  await message.fill("Read the latest P&L");
  await message.press("Enter");
  const answer = panel.locator(".mx-turn-assistant .mx-reading-line").first();
  await expect(answer).toHaveCSS("font-size", "17.5px");
  await expect(answer.locator("button.mx-reading-source").first()).toHaveCSS("font-size", "16.25px");
});

test("assistant composer gives the draft and sizing mirror a 22px line height", async ({page}, info) => {
  test.skip(info.project.name !== "mobile", "Check four lines in phone WebKit.");
  await fixtures(page);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const input = page.locator(".mx-assistant-input");
  const draft = input.locator("textarea");
  await draft.fill("First\nSecond\nThird\nFourth");

  await expect.poll(() => input.evaluate(node => ({
    draft: getComputedStyle(node.querySelector("textarea")!).lineHeight,
    mirror: getComputedStyle(node, "::after").lineHeight,
    height: node.getBoundingClientRect().height,
  }))).toEqual({draft:"22px", mirror:"22px", height:96});
});

test("assistant composer keeps a 4px input radius at a 125% root font", async ({page}) => {
  await fixtures(page);
  await page.goto("/");
  await page.locator("html").evaluate(node => { node.style.fontSize = "125%"; });
  await page.locator("[data-assistant-trigger]").click();
  await expect(page.locator(".mx-assistant-input textarea")).toHaveCSS("border-radius", "4px");
});

test("citation hit-area margins compensate for the fixed target at a 12px root", async ({page}, info) => {
  await fixtures(page);
  await page.goto("/");
  await page.locator("html").evaluate(node => { node.style.fontSize = "75%"; });
  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  const citation = digest.locator("button.mx-reading-source").first();
  const coarse = info.project.name === "mobile";
  await expect(citation).toHaveCSS("min-height", coarse ? "44px" : "40px");
  await expect.soft.poll(() => citation.evaluate(node => {
    const style = getComputedStyle(node);
    return [style.marginTop, style.marginBottom];
  })).toEqual(coarse ? ["-12px", "-12px"] : ["-10px", "-10px"]);
  const action = await previewCitation(page, citation);
  await expect(action).toHaveCSS("min-height", coarse ? "44px" : "40px");
  await expect(action).toHaveCSS("margin-bottom", "-8px");
});

test("assistant reply controls keep their offsets at a 125% root font", async ({page}, info) => {
  await fixtures(page);
  await page.goto("/");
  await page.locator("html").evaluate(node => { node.style.fontSize = "125%"; });
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const draft = panel.locator("textarea");
  await draft.fill("What was net P&L?");
  await draft.press("Enter");
  const reply = panel.locator('[data-turn-status="completed"]');
  const summary = reply.locator(".mx-assistant-steps summary");
  const coarse = info.project.name === "mobile";
  await expect(summary).toHaveCSS("min-height", coarse ? "44px" : "40px");
  await expect.soft(summary).toHaveCSS("margin-top", coarse ? "0px" : "-8px");
  await expect.soft(summary).toHaveCSS("margin-bottom", coarse ? "0px" : "-8px");
  await expect.poll(() => reply.locator(".mx-assistant-turn-actions").evaluate(node => {
    const style = getComputedStyle(node);
    return [style.marginTop, style.marginLeft, style.marginRight];
  })).toEqual(["-6px", "-8px", "-8px"]);
});

test("an older prompt keeps its disabled edit action dim during a reply", async ({page}, info) => {
  const fine = info.project.name === "desktop";
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const draft = panel.getByRole("textbox", {name:"Message"});
  await draft.fill("What was net P&L?");
  await draft.press("Enter");
  const prompt = panel.locator(".mx-turn-user").filter({hasText:"What was net P&L?"});
  const edit = prompt.getByRole("button", {name:"Edit prompt"});
  await expect(edit).toBeEnabled();
  if (fine) await prompt.hover();
  await expect(edit).toHaveCSS("opacity", "1");

  const { promise: held, resolve: release } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/chat*", async route => {
    await held;
    await route.abort().catch(() => {});
  });
  try {
    await draft.fill("Tell me more");
    await draft.press("Enter");
    await expect(panel.locator('[data-turn-status="streaming"]')).toBeVisible();
    await expect(edit).toBeDisabled();
    if (fine) await prompt.hover();
    await expect(edit).toHaveCSS("opacity", "0.5");
  } finally {
    release();
  }
});

test("a passive readiness response preserves every keystroke during typing", async ({page}, info) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.clock.setFixedTime(new Date("2026-03-01T12:00:00Z"));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const draft = panel.getByRole("textbox", {name:"Message"});
  const send = panel.getByRole("button", {name:"Send"});
  await draft.focus();
  await expect(draft).toBeFocused();
  await page.keyboard.type("Continue");
  await expect(draft).toHaveValue("Continue");

  const { promise: held, resolve: release } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/status", async route => {
    await held;
    await route.fulfill({json:{ready:true, code:null}});
  });
  const sends: string[] = [];
  page.on("request", request => {
    if (new URL(request.url()).pathname.endsWith("/assistant/chat")) sends.push(request.url());
  });
  await page.clock.setFixedTime(new Date("2026-03-01T12:00:31Z"));
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  try {
    await expect(panel.getByText("Checking connection…")).toBeVisible();
    await page.exposeFunction("releaseReadiness", release);
    await page.evaluate(() => document.addEventListener("keydown", () => {
      void (window as typeof window & {releaseReadiness: () => Promise<void>}).releaseReadiness();
    }, {once:true}));
    await page.keyboard.type("s");
    await expect(panel.getByText("Checking connection…")).toBeHidden();
    await page.keyboard.type(" the check");
    await expect(draft).toHaveValue("Continues the check");
    await expect(send).toBeEnabled();
    await expect(draft).toBeFocused();
    expect(sends).toEqual([]);
    if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-typing-through-readiness.png")});
  } finally { release(); }
});

test("a passive readiness check leaves focus on the wide workspace", async ({page}) => {
  await page.setViewportSize({width:1440, height:900});
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.clock.setFixedTime(new Date("2026-03-01T12:00:00Z"));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  await expect(panel.getByRole("textbox", {name:"Message"})).toBeFocused();
  const skip = page.getByRole("link", {name:"Skip to content"});
  await skip.focus();
  await expect(skip).toBeFocused();

  const { promise: held, resolve: release } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/status", async route => {
    await held;
    await route.fulfill({json:{ready:true, code:null}});
  });
  await page.clock.setFixedTime(new Date("2026-03-01T12:00:31Z"));
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  const checking = panel.getByText("Checking connection…");
  try {
    await expect(checking).toBeVisible();
    await expect(skip).toBeFocused();
  } finally { release(); }
  await expect(checking).toBeHidden();
  await expect(skip).toBeFocused();
});

for (const outcome of ["draft", "history button", "reopened draft", "Control+j", "Meta+j", "changed settings", "withdrawn"] as const) {
  test("stale consent revalidation keeps panel focus: " + outcome, async ({page}, info) => {
    await page.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
    await page.clock.setFixedTime(new Date("2026-03-01T12:00:00Z"));
    await fixtures(page);
    await page.goto("/");
    await page.locator("[data-assistant-trigger]").click();
    const panel = page.locator("#mx-assistant-panel");
    const draft = panel.getByRole("textbox", {name:"Message"});
    await draft.click();
    await draft.fill("Keep this draft");
    await expect(draft).toHaveValue("Keep this draft");
    const shots = process.env.ASSISTANT_SCREENSHOTS;
    const control = outcome === "history button" ? panel.getByRole("button", {name:"Conversation history"}) : draft;
    await control.focus();
    await expect(control).toBeFocused();
    const sends: string[] = [];
    page.on("request", request => {
      if (new URL(request.url()).pathname.endsWith("/assistant/chat")) sends.push(request.url());
    });
    const shortcut = outcome === "Control+j" || outcome === "Meta+j";
    if (shortcut || outcome === "reopened draft") {
      await page.keyboard.press("Escape");
      await expect(page.locator("[data-assistant-trigger]")).toBeFocused();
      if (shortcut) {
        const skip = page.getByRole("link", {name:"Skip to content"});
        await skip.focus();
        await expect(skip).toBeFocused();
      }
    }

    const { promise: response, resolve: release } = Promise.withResolvers<void>();
    await page.route("**/api/backend/assistant/status", async route => {
      await response;
      const ready = outcome !== "withdrawn";
      await route.fulfill({json:{ready,code:ready ? null : "assistant_disabled"}});
    });
    await page.clock.setFixedTime(new Date("2026-03-01T12:00:31Z"));
    if (shortcut) await assistantShortcut(page);
    else if (outcome === "reopened draft") await page.locator("[data-assistant-trigger]").click();
    else if (outcome === "changed settings") await page.evaluate(() => window.dispatchEvent(
      new StorageEvent("storage",{key:"trading_max-assistant-settings-revision",newValue:"2"})));
    else if (outcome === "withdrawn") await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
    else await page.evaluate(() => window.dispatchEvent(new Event("focus")));
    try {
      await expect(panel.getByText("Checking connection…")).toBeVisible();
      if (shortcut) await expect.soft(panel.getByRole("button", {name:"Close sidebar"})).toBeFocused({timeout:1000});
      await expect.soft(panel.locator(":focus"), "focus during the check").toHaveCount(1, {timeout:1000});
      if (shots && outcome === "draft") await page.screenshot({path:join(shots,info.project.name + "-checking-focus.png")});
      if (shortcut || outcome === "reopened draft" || outcome === "changed settings") {
        if (await panel.getAttribute("role") === "dialog") {
          for (const key of ["Tab", "Shift+Tab"]) {
            await page.keyboard.press(key);
            await expect(panel.getByRole("button", {name:"Close sidebar"})).toBeFocused();
          }
        }
      } else {
        await expect(control).toBeFocused();
        if (outcome === "draft") {
          await expect(panel.getByRole("button", {name:"Send"})).toBeDisabled();
          await panel.locator("form").evaluate(form => (form as HTMLFormElement).requestSubmit());
          await page.keyboard.press("Enter");
          await expect(draft).toHaveValue("Keep this draft");
        }
      }
    } finally {
      release();
    }
    expect(sends).toEqual([]);
    if (outcome === "withdrawn") {
      await expect(panel.getByRole("link", {name:"Open Settings"})).toBeVisible();
      await expect(panel.getByRole("button", {name:"Close sidebar"})).toBeFocused();
      await expect(draft).toHaveCount(0);
      if (shots) await page.screenshot({path:join(shots,info.project.name + "-withdrawn-focus.png")});
    } else {
      await expect(panel.getByText("Checking connection…")).toBeHidden();
      await expect(draft).toHaveValue("Keep this draft");
      if (info.project.name === "mobile" && outcome === "reopened draft") {
        await expect(panel.getByRole("button", {name:"Close sidebar"})).toBeFocused();
        await draft.focus();
      }
      await expect(control).toBeFocused();
      if (shots && outcome === "draft") await page.screenshot({path:join(shots,info.project.name + "-restored-focus.png")});
      await page.keyboard.press("Tab");
      await expect(panel.locator(":focus")).toHaveCount(1);
    }
  });
}

test("a historical dividend in chat reopens its published amount and basis", async ({page}, info) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale","en"));
  const row = historicalDividend.data.items[0];
  const chunks = [{type:"start",messageId:"dividend"},{type:"start-step"},
    {type:"tool-input-available",toolCallId:"d",toolName:"news_and_events",input:{args:{scope:"invest",ticker:row.ticker,start:row.date,end:row.date}}},
    {type:"tool-output-available",toolCallId:"d",output:historicalDividend},
    {type:"text-start",id:"t"},{type:"text-delta",id:"t",delta:`{{/data/items/0/amount}} [${historicalDividend.evidence_id}]\n{{insufficient-evidence}} [inference]`},
    {type:"text-end",id:"t"},{type:"finish-step"},{type:"finish",finishReason:"stop"}];
  await page.route("**/api/backend/assistant/chat*", route => route.fulfill({
    headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
    body:chunks.map(c => "data: " + JSON.stringify(c) + "\n\n").join("") + "data: [DONE]\n\n",
  }));
  await page.route("**/api/backend/publications/**/events/upcoming?**", route => {
    const url = new URL(route.request().url());
    expect(url.pathname).toContain("/publications/" + historicalDividend.snapshot_id + "/");
    expect(Object.fromEntries(url.searchParams)).toEqual({ticker:row.ticker,kind:"dividend",eventId:row.evidence_id});
    return route.fulfill({json:row});
  });
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.locator(".mx-assistant-questions button").first().click();
  const disclosure = await previewCitation(page, page.locator(".mx-turn-assistant").getByRole("button", {name:/^Disclosure /}));
  await disclosure.click({timeout:3000});
  const target = page.locator("[data-reading-event]");
  await expect(target).toContainText("USD 0.375 per share");
  await expect(target).toContainText("Provider-adjusted per share");
  await expect(target).toContainText(row.date);
  if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-historical-dividend.png")});
});

async function streamHistoricalEventReplies(page: Page, turns: string[][], output = historicalEvents, field: "date" | "local_date" = "date") {
  const items = output.data.items;
  let next = 0;
  await page.route("**/api/backend/assistant/chat*", route => {
    const id = "historical-" + next;
    const lines = turns[next++].map(kind =>
      `{{/data/items/${items.findIndex(row => row.kind === kind)}/${field}}} [${output.evidence_id}]`);
    if (lines.length === 1) lines.push("{{insufficient-evidence}} [inference]");
    const text = lines.join("\n");
    const chunks = [{type:"start",messageId:id},{type:"start-step"},
      {type:"tool-input-available",toolCallId:id,toolName:"news_and_events",input:{args:{scope:"invest",start:output.data.start,end:output.data.end}}},
      {type:"tool-output-available",toolCallId:id,output},
      {type:"text-start",id},{type:"text-delta",id,delta:text},{type:"text-end",id},
      {type:"finish-step"},{type:"finish",finishReason:"stop"}];
    return route.fulfill({headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
      body:chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("") + "data: [DONE]\n\n"});
  });
}

test("mixed historical event replies retain their published dates and citations", async ({page}, info) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  const items = historicalEvents.data.items;
  const turns = [
    ["news", "earnings", "ex_dividend", "dividend"],
    ["earnings", "dividend", "ex_dividend", "dividend_pay"],
    ["news", "rating_change", "filing", "own_trade"],
  ];
  await streamHistoricalEventReplies(page, turns);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const input = page.getByRole("textbox",{name:"Message"});
  for (const [index,kinds] of turns.entries()) {
    await input.fill(kinds.join(", "));
    await input.press("Enter");
    const reply = page.locator(".mx-turn-assistant").nth(index);
    for (const [i,kind] of kinds.entries()) {
      const row = items.find(item => item.kind === kind)!;
      const line = reply.locator(".mx-reading-line").nth(i);
      await expect(line).toContainText(row.title_en);
      await expect(line).toContainText(formatCalendarDate(row.date, "en"));
      const link = await previewCitation(page, line.locator("button.mx-reading-source"));
      if (kind === "news" || kind === "filing" || kind === "rating_change") {
        await expect(link).toHaveAttribute("href", row.source_url!);
      } else if (kind === "own_trade") {
        await expect(link).toHaveAttribute("href", /\/review\?account=A/);
      } else {
        const args = new URL((await link.getAttribute("href"))!, page.url()).searchParams;
        expect(Object.fromEntries(args)).toMatchObject({snapshotId:historicalEvents.snapshot_id,
          calendarEventId:row.evidence_id, event:kind === "ex_dividend" ? "exDividend" : kind, ticker:row.ticker});
      }
      await dismissCitation(page);
    }
    if (process.env.ASSISTANT_SCREENSHOTS) await page.screenshot({path:join(process.env.ASSISTANT_SCREENSHOTS,info.project.name+"-historical-dates-"+index+".png")});
  }
});

async function openDraftBeforeStatusCheck(page: Page) {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.clock.setFixedTime(new Date("2026-03-01T12:00:00Z"));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const draft = panel.getByRole("textbox", {name:"Message"});
  await draft.focus();
  await expect(draft).toBeFocused();
  await page.keyboard.type("Continue");
  await expect(draft).toHaveValue("Continue");
  return {panel, draft, send:panel.getByRole("button", {name:"Send"})};
}

type StatusOutcome = 200 | 503 | "network error" | "provider_not_configured";

async function holdPassiveStatus(page: Page, time = "2026-03-01T12:00:31Z") {
  const { promise: held, resolve: release } = Promise.withResolvers<StatusOutcome>();
  await page.route("**/api/backend/assistant/status", async route => {
    const status = await held;
    if (status === "network error") return route.abort("failed");
    if (status === "provider_not_configured") return route.fulfill({json:{ready:false, code:status}});
    await route.fulfill({status, json:status === 200 ? {ready:true,code:null} : {detail:"Temporarily unavailable"}});
  }, {times:1});
  await page.clock.setFixedTime(new Date(time));
  await page.evaluate(() => window.dispatchEvent(new Event("focus")));
  await expect(page.locator("#mx-assistant-panel").getByText("Checking connection…")).toBeVisible();
  return release;
}

for (const failure of [503, "network error", "provider_not_configured"] as const) test(
  "a passive status failure preserves the draft until readiness recovers (" + failure + ")", async ({page}) => {
  const {panel, draft, send} = await openDraftBeforeStatusCheck(page);
  const posts: string[] = [];
  page.on("request", request => {
    if (new URL(request.url()).pathname.endsWith("/assistant/chat")) posts.push(request.postDataJSON().messages[0].parts[0].text);
  });
  const fail = await holdPassiveStatus(page);
  await expect(send).toBeDisabled();
  await page.keyboard.type("s through recovery");
  await expect(draft).toHaveValue("Continues through recovery");
  fail(failure);
  await expect(failure === "provider_not_configured" ? panel.getByRole("link", {name:"Open Settings"})
    : panel.getByRole("button", {name:"Retry", exact:true})).toBeVisible();
  await expect(draft).toBeHidden();
  if (failure === "provider_not_configured") await expect(panel.getByText("Check the model connection in Settings.")).toBeVisible();
  const retry = await holdPassiveStatus(page, "2026-03-01T12:01:02Z");
  await panel.locator("form").evaluateAll(forms => forms.forEach(form => (form as HTMLFormElement).requestSubmit()));
  expect(posts).toEqual([]);
  retry(200);
  await expect(draft).toBeFocused();
  await expect(draft).toHaveValue("Continues through recovery");
  await expect(send).toBeEnabled();
  await page.keyboard.press("Enter");
  await expect.poll(() => posts).toEqual(["Continues through recovery"]);
});

test("a status failure after profile confirmation retains the hidden draft", async ({page}) => {
  const {panel, draft, send} = await openDraftBeforeStatusCheck(page);
  const failed = page.waitForResponse(res => res.url().endsWith("/assistant/status") && res.status() === 503);
  await page.route("**/api/backend/assistant/status", route => route.fulfill({status:503, json:{detail:"Temporarily unavailable"}}), {times:1});
  await page.evaluate(() => window.dispatchEvent(new StorageEvent("storage", {
    key:"trading_max-assistant-settings-revision", newValue:"2",
  })));
  await failed;
  await expect(panel.getByRole("button", {name:"Retry", exact:true})).toBeVisible();
  await expect(draft).toBeHidden();
  const retry = await holdPassiveStatus(page);
  await expect(draft).toBeHidden();
  retry(200);
  await expect(draft).toBeFocused();
  await expect(draft).toHaveValue("Continue");
  await expect(send).toBeEnabled();
});

test("narrowing restores Message when the remembered Send button is disabled", async ({page}) => {
  await page.setViewportSize({width:1440, height:900});
  const {panel, draft, send} = await openDraftBeforeStatusCheck(page);
  await send.focus();
  await expect(send).toBeFocused();
  const skip = page.getByRole("link", {name:"Skip to content"});
  await skip.focus();
  await expect(skip).toBeFocused();

  const release = await holdPassiveStatus(page);
  try {
    await expect(send).toBeDisabled();
    await expect(skip).toBeFocused();
    await page.setViewportSize({width:1100, height:900});
    await expect(panel).toHaveRole("dialog");
    await expect(draft).toBeFocused();
    await page.keyboard.type(" typing");
    await expect(draft).toHaveValue("Continue typing");
  } finally { release(200); }
});

test("a Broker citation opens the retained decision and reports expiry", async ({page}) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await streamHistoricalEventReplies(page, [["own_trade", "earnings"]]);
  const trade = historicalEvents.data.items.find(row => row.kind === "own_trade")!;
  const snapshot = historicalEvents.snapshot_id;
  let state: "available" | "missing" | "expired" = "available";
  const requests: (string | null)[] = [];
  await page.route("**/api/backend/dashboard/lens/account-analysis?**", route => {
    const run = new URL(route.request().url()).searchParams.get("runId");
    requests.push(run);
    if (run === snapshot && state === "expired") return route.fulfill({status:404, json:{detail:"snapshot not found"}});
    const decision = {date:trade.date,ticker:trade.ticker,side:trade.side,kind:"B",amountGbp:125,
      name:run === snapshot ? "Original synthetic fill" : "Replacement synthetic fill",observedDays:2,events:[]};
    return route.fulfill({json:{runId:run ?? "newer",accounts:[],holdings:[],nav:[],brokerAsOf:trade.date,
      selectedAccountDecisions:{status:"available",asOf:trade.date,decisions:state === "missing" ? [] : [decision]}}});
  });
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const draft = page.getByRole("textbox", {name:"Message"});
  await draft.focus();
  await page.keyboard.type("When was the purchase?");
  await page.getByRole("button", {name:"Send"}).click();
  const source = page.locator(".mx-turn-assistant").getByRole("button", {name:/^Broker /});
  await (await previewCitation(page, source)).click();
  await expect(page).toHaveURL(url => url.pathname === "/review" && url.searchParams.get("snapshotId") === snapshot);
  await expect.poll(() => requests[0]).toBe(snapshot);
  await expect(page.locator(".mx-decision-focus")).toContainText("Original synthetic fill");
  const decision = page.locator(".mx-decision-focus .mx-row-link");
  await expect(decision).toBeFocused();
  if (!await source.isVisible()) await page.locator("[data-assistant-trigger]").click();
  await (await previewCitation(page, source)).click();
  await expect(decision).toBeFocused();
  if (!await page.locator(".mx-assistant-scope").isVisible()) await page.locator("[data-assistant-trigger]").click();
  await expect(page.locator(".mx-assistant-scope")).toContainText("Trade decision");
  await page.route("**/api/backend/assistant/chat*", route =>
    route.fulfill({status:429, json:{detail:{code:"provider_rate_limited"}}}));
  await draft.fill("Explain this trade");
  const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await draft.press("Enter");
  expect((await sent).postDataJSON().context).toMatchObject({
    page:"review", scope:"invest", ticker:trade.ticker, snapshotId:snapshot,
    observation:{kind:"decision", date:trade.date, side:trade.side, ordinal:0},
  });
  for (const outcome of ["missing", "expired"] as const) {
    state = outcome;
    await page.reload();
    await expect(page.getByText(outcome === "expired" ? "Cited publication unavailable" : "Cited decision unavailable")).toBeVisible();
    await expect(page.locator(".mx-decision-focus")).toHaveCount(0);
  }
  expect(requests.every(run => run === snapshot)).toBe(true);
});

for (const [zone, localDay] of [
  ["America/New_York", "2026-11-24"], ["Europe/London", "2026-11-25"], ["Asia/Tokyo", "2026-11-25"],
]) {
  test("an overnight Broker citation opens the original ledger decision in " + zone, async ({page}) => {
    await fixtures(page);
    await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
    await page.route("**/api/backend/profile", route => route.fulfill({json:{accountLabels:{}, assistantVisible:true, assistantEnabled:true, timeZone:zone}}));
    const output = structuredClone(historicalEvents);
    const trade = output.data.items.find(row => row.kind === "own_trade")!;
    trade.instant = "2026-11-25T00:30:00Z";
    trade.local_date = localDay;
    await streamHistoricalEventReplies(page, [["own_trade"]], output, "local_date");
    await page.route("**/api/backend/dashboard/lens/account-analysis?**", route => {
      const run = new URL(route.request().url()).searchParams.get("runId");
      expect(run).toBe(output.snapshot_id);
      const shared = {ticker:trade.ticker, side:"buy", kind:"B", observedDays:2, events:[]};
      return route.fulfill({json:{runId:run, accounts:[], holdings:[], nav:[], brokerAsOf:trade.date, selectedAccountDecisions:{
        status:"available", asOf:trade.date, decisions:[
          {...shared, date:"2026-11-24", amountGbp:35, name:"Earlier synthetic fill"},
          {...shared, date:"2026-11-25", amountGbp:125, name:"Original synthetic fill"},
        ],
      }}});
    });
    await page.goto("/");
    await page.locator("[data-assistant-trigger]").click();
    const draft = page.getByRole("textbox", {name:"Message"});
    await draft.fill("When was the original synthetic purchase?");
    await draft.press("Enter");
    const reply = page.locator(".mx-turn-assistant");
    await expect(reply).toContainText(formatCalendarDate(localDay, "en"));
    await (await previewCitation(page, reply.getByRole("button", {name:/^Broker /}).first())).click();
    const decision = page.locator(".mx-decision-focus");
    await expect(decision).toContainText("£125");
    await expect(decision).toContainText("Original synthetic fill");
  });
}

test("first approval focuses MaxAI after the opening consent check", async ({page}, info) => {
  if (info.project.name === "mobile") await page.setViewportSize({width:390,height:844});
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  const { promise: held, resolve: approve } = Promise.withResolvers<void>();
  await page.route("**/api/backend/assistant/status", async route => {
    await held;
    await route.fulfill({json:{ready:true,code:null}});
  });
  await page.goto("/");
  await assistantShortcut(page);
  const panel = page.locator("#mx-assistant-panel");
  try { await expect(panel.getByRole("button", {name:"Close sidebar"})).toBeFocused(); }
  finally { approve(); }
  const draft = panel.getByRole("textbox", {name:"Message"});
  await expect(draft).toBeFocused();
  await page.keyboard.type("First message");
  await expect(draft).toHaveValue("First message");
});

test("handoff scope pill and past user turns keep their resolved context", async ({page}) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({
    json:[{id:"mixed", title:"Saved context check"}],
  }));
  await page.route("**/api/backend/assistant/conversations/mixed", route => route.fulfill({
    json:{
      id:"mixed",
      messages:[
        {id:"legacy-u", role:"user", parts:[{type:"text", text:"Older question without context"}]},
        {id:"scoped-u", role:"user", metadata:{turnContext:{page:"analytics", scope:"isa", range:"3M", snapshotId:"synthetic"}},
          parts:[{type:"text", text:"Scoped ISA question"}]},
      ],
    },
  }));
  await page.goto("/?scope=isa&range=1M");
  const digest = page.locator(".mx-digest");
  await expect(digest).toContainText("全部投资账户");
  await digest.locator(".mx-digest-toggle").click();
  await digest.locator(".mx-reading-actions button").first().click();

  const scopePill = page.locator(".mx-assistant-scope");
  await expect(scopePill).toHaveText("日报 · 全部投资账户 · 1D");
  const input = page.locator(".mx-assistant-composer textarea");
  const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await input.press("Enter");
  expect((await sent).postDataJSON().context).toMatchObject({page:"overview", role:"daily", scope:"broker_total", range:"1D"});
  await expect(page.locator(".mx-turn-user .mx-assistant-turn-context").first()).toHaveText("日报 · 全部投资账户 · 1D");

  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();
  await expect(page.locator(".mx-assistant-scope")).toHaveText("收益与风险 · ISA · 3M");
  await page.locator(".mx-assistant-composer textarea").fill("ISA 区间表现如何？");
  await page.locator(".mx-assistant-composer textarea").press("Enter");
  await expect(page.locator(".mx-turn-user .mx-assistant-turn-context").first()).toHaveText("收益与风险 · ISA · 3M");

  await page.getByRole("button", {name:"历史对话"}).click();
  await page.getByRole("button", {name:"Saved context check", exact:true}).click();
  const turns = page.locator(".mx-turn-user");
  await expect(turns).toHaveCount(2);
  await expect(turns.nth(0)).toHaveText("Older question without context");
  await expect(turns.nth(0).locator(".mx-assistant-turn-context")).toHaveCount(0);
  await expect(turns.nth(1).locator(".mx-assistant-turn-context")).toHaveText("收益与风险 · ISA · 3M");
});

type HeldChatPage = typeof window & {
  chatRequests: number;
  pushHeldChat: (chunks: unknown[], finish: boolean) => void;
};

async function holdNextChatStream(page: Page, snapshotId?: string) {
  await page.addInitScript(snapshotId => {
    const originalFetch = window.fetch.bind(window);
    const encoder = new TextEncoder();
    const pending: Uint8Array[] = [];
    const chat = window as HeldChatPage;
    chat.chatRequests = 0;
    let finished = false;
    let cancelled = false;
    let controller: ReadableStreamDefaultController<Uint8Array> | undefined;
    chat.pushHeldChat = (chunks, finish) => {
      if (cancelled) return;
      const data = chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("")
        + (finish ? "data: [DONE]\n\n" : "");
      finished = finish;
      const bytes = encoder.encode(data);
      if (!controller) {
        pending.push(bytes);
        return;
      }
      controller.enqueue(bytes);
      if (finish) controller.close();
    };
    window.fetch = (input, init) => {
      const url = new URL(input instanceof Request ? input.url : String(input), location.href);
      if (!url.pathname.endsWith("/assistant/chat")) return originalFetch(input, init);
      chat.chatRequests++;
      if (chat.chatRequests > 1) return originalFetch(input, init);
      const stream = new ReadableStream<Uint8Array>({
        start(sink) {
          controller = sink;
          pending.forEach(chunk => sink.enqueue(chunk));
          if (finished) sink.close();
        },
        cancel() {
          cancelled = true;
        },
      });
      return Promise.resolve(new Response(stream, {
        headers: { "content-type": "text/event-stream", "x-vercel-ai-ui-message-stream": "v1",
          ...(snapshotId ? { "x-assistant-snapshot-id": snapshotId } : {}) },
      }));
    };
  }, snapshotId);
  return (chunks: unknown[], finish = false) => page.evaluate(
    ({ chunks, finish }) => (window as HeldChatPage).pushHeldChat(chunks, finish), { chunks, finish },
  );
}

test("Analytics sends the displayed range, custom dates and saved benchmark", async ({page}) => {
  await page.addInitScript(() => localStorage.setItem("trading_max-performance-benchmark", "QQQ"));
  await fixtures(page);
  for (const custom of [false, true]) {
    const dates = custom ? "&returnFrom=2026-01-06&returnTo=2026-01-20" : "";
    await page.goto("/analytics?view=returns&scope=isa&range=1D" + dates);
    await page.locator("[data-assistant-trigger]").click();
    const pill = page.locator(".mx-assistant-scope");
    await expect(pill).toContainText("ISA");
    await expect(pill).toContainText("QQQ");
    await expect(pill).not.toContainText("1D");
    if (custom) {
      await expect(pill).toContainText(formatCalendarDate("2026-01-06", "zh"));
      await expect(pill).toContainText(formatCalendarDate("2026-01-20", "zh"));
    } else {
      await expect(pill).toContainText("3M");
    }
    const composer = page.getByRole("textbox", {name:"消息"});
    await composer.fill("How did this period compare?");
    const request = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
    await composer.press("Enter");
    const body = (await request).postDataJSON();
    expect(body.context).toMatchObject(custom
      ? {page:"analytics", scope:"isa", range:"ALL", start:"2026-01-06", end:"2026-01-20", benchmark:"QQQ"}
      : {page:"analytics", scope:"isa", range:"3M", benchmark:"QQQ"});
    await expect(page.locator(".mx-assistant-turn-context")).toHaveText(await pill.innerText());
  }
});

test("Holdings uses its displayed account and look-through stays combined", async ({page}) => {
  await fixtures(page);
  for (const lookThrough of [false, true]) {
    await page.goto("/holdings?account=A&scope=isa&range=3M" + (lookThrough ? "&view=lookthrough" : ""));
    await page.locator("[data-assistant-trigger]").click();
    const pill = page.locator(".mx-assistant-scope");
    await expect(pill).toHaveText("持仓与穿透 · " + (lookThrough ? "全部投资账户" : "投资账户"));
  }
});

test("opening an ISA holding from all accounts sends that row's scope and ticker", async ({page}) => {
  await fixtures(page);
  await page.route("**/dashboard/lens/holdings-positions*", route => {
    const lens = backendFixture(new URL(route.request().url())) as DashboardLens;
    const holding = lens.holdings?.[0];
    return route.fulfill({json:{...lens, holdings:[
      {...holding, account:"A", name:"Synthetic Invest position"},
      {...holding, account:"B", name:"Synthetic ISA position"},
    ]}});
  });
  await page.goto("/holdings");
  await page.getByRole("button", {name:/Synthetic ISA position/}).click();
  await expect(page.locator(".mx-position-drawer")).toBeVisible();
  await assistantShortcut(page);
  await expect(page.locator(".mx-assistant-scope")).toHaveText("持仓与穿透 · SYNT · ISA");
  const composer = page.locator(".mx-assistant-composer textarea");
  await composer.fill("What do I hold here?");
  const submitted = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await submitted).postDataJSON().context).toMatchObject({
    page:"holdings", ticker:"SYNT", scope:"isa", snapshotId:"synthetic-loading",
  });
  await assistantShortcut(page);
  await page.getByRole("button", {name:"关闭持仓明细", exact:true}).click();
  await assistantShortcut(page);
  await expect(page.locator(".mx-assistant-scope")).toHaveText("持仓与穿透 · 全部投资账户");
});

test("Review binds the Habits card question and uses the focused trade for typed chat", async ({page}) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/chat*", route =>
    route.fulfill({status:429, json:{detail:{code:"provider_rate_limited"}}}));
  await page.route("**/api/backend/dashboard/lens/account-analysis?**", route => {
    const trade = {date:"2026-02-03", ticker:"SYNT", side:"buy", kind:"B", amountGbp:125, observedDays:2, events:[]};
    return route.fulfill({json:{runId:"retained-review", accounts:[],holdings:[],nav:[],
      selectedAccountDecisions:{status:"available", decisions:[
        {...trade, name:"First synthetic listing"}, {...trade, name:"Second synthetic listing"},
      ]}}});
  });
  await page.goto("/review?account=A&decision=2026-02-03.buy.SYNT&reviewOrdinal=1&snapshotId=retained-review");
  await expect(page.locator(".mx-decision-focus")).toContainText("Second synthetic listing");
  await page.locator("[data-assistant-trigger]").click();
  const opening = page.locator(".mx-assistant-opening");
  await expect(opening.getByRole("heading")).toContainText("习惯");
  const suggested = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await opening.getByRole("button", {name:/这个习惯出现过多少次/}).click();
  const {context} = (await suggested).postDataJSON();
  expect(context).toMatchObject({page:"review", role:"habits", scope:"invest", snapshotId:"retained-review",
    object:{scope:"invest"}});
  expect(context).not.toHaveProperty("observation");
  await expect(page.locator(".mx-turn-assistant")).toHaveAttribute("data-turn-status", "rate_limited");
  const composer = page.getByRole("textbox", {name:"消息"});
  await composer.fill("Why did this fill move?");
  const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await sent).postDataJSON().context).toMatchObject({
    page:"review", scope:"invest", ticker:"SYNT", snapshotId:"retained-review",
    observation:{kind:"decision", date:"2026-02-03", side:"buy", ordinal:1},
  });
});

test("look-through chat keeps the open drawer publication and follows later selections", async ({page, isMobile}) => {
  test.skip(isMobile, "The phone opens the reading sheet instead of the persistent drawer.");
  await fixtures(page);
  let refreshed = false;
  const publication = () => refreshed ? "fresh-exposure" : "retained-exposure";
  await page.route("**/api/backend/health", route => route.fulfill({
    json:{service:"trading_max-api", status:"ok", latestRunId:publication()},
  }));
  await page.route("**/api/backend/dashboard/lens/holdings-lookthrough*", route => {
    const lens = backendFixture(new URL(route.request().url())) as DashboardLens;
    const lookthrough = lens.lookthrough!;
    return route.fulfill({json:{...lens, runId:publication(),
      lookthrough:{...lookthrough, positions:[{...lookthrough.positions[0],
        name: refreshed ? "Updated exposure" : "Original exposure",
        valueGbp: refreshed ? 900 : 200,
      }, {...lookthrough.positions[1], name:"Second exposure"}]},
    }});
  });
  await page.goto("/holdings?view=lookthrough");
  const composer = page.locator(".mx-assistant-composer textarea");
  await assistantShortcut(page);
  await expect(composer).toBeVisible();
  await assistantShortcut(page);
  await expect(composer).toBeHidden();
  await page.locator(".mx-table-button", {hasText:"Original exposure"}).click();
  await expect(page.getByRole("dialog")).toContainText("Original exposure");
  refreshed = true;
  await page.clock.setFixedTime(new Date(Date.now() + 60_000));
  await page.evaluate(() => document.dispatchEvent(new Event("visibilitychange")));
  await expect(page.locator(".mx-table-button", {hasText:"Updated exposure"})).toHaveCount(1);
  await expect(page.getByRole("dialog")).toContainText("Original exposure");
  await assistantShortcut(page);
  await expect(page.locator(".mx-assistant-scope")).toContainText("敞口 · SYNT");
  const sheetBox = (await page.getByRole("dialog").boundingBox())!;
  const assistantBox = (await page.locator("#mx-assistant-panel").boundingBox())!;
  expect(sheetBox.x + sheetBox.width).toBeLessThanOrEqual(assistantBox.x);
  await composer.fill("What is this exposure?");
  const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await sent).postDataJSON().context).toMatchObject({
    page:"holdings", scope:"broker_total", role:"exposure", snapshotId:"retained-exposure",
    object:{dimension:"company", category:"SYNT", entityId:"SYNT"},
  });
  await expect(page.locator(".mx-assistant-turn-context").first()).toContainText("敞口 · SYNT");
  await page.getByRole("dialog").getByRole("button", {name:/关闭底层敞口|Close underlying exposure/}).click();
  const pill = page.locator(".mx-assistant-scope");
  await expect(pill).toHaveText("持仓与穿透 · 全部投资账户");
  await composer.fill("What is my total exposure?");
  await expect(page.locator(".mx-exposure-sheet-docked")).toHaveCount(0);
  await expect(composer).toBeFocused();
  await expect(page.getByRole("button", {name:"发送", exact:true})).toBeEnabled();
  const closed = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await closed).postDataJSON().context).toEqual({
    page:"holdings", scope:"broker_total", snapshotId:"fresh-exposure", timezone:expect.any(String),
  });

  await page.locator(".mx-table-button", {hasText:"Second exposure"}).click();
  await expect(page.getByRole("dialog")).toContainText("Second exposure");
  await expect(pill).toContainText("敞口 · SYN1");
  await composer.fill("What is the second exposure?");
  await expect(page.getByRole("button", {name:"发送", exact:true})).toBeEnabled();
  const next = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  expect((await next).postDataJSON().context).toMatchObject({
    page:"holdings", scope:"broker_total", role:"exposure", snapshotId:"fresh-exposure",
    object:{dimension:"company", category:"SYN1", entityId:"SYN1"},
  });
  await expect(page.locator(".mx-assistant-turn-context")).toHaveText([
    "敞口 · SYNT · 全部投资账户", "持仓与穿透 · 全部投资账户", "敞口 · SYN1 · 全部投资账户",
  ]);
  await expect(page).toHaveURL(/\/holdings\?view=lookthrough$/);
});

test("Markets keeps market context for an open sector on fresh and stale boards", async ({page,isMobile}) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/roles/market-sector/reading", route =>
    route.fulfill({contentType:"application/x-ndjson", body:JSON.stringify({type:"result", reading:{
      role:"market-sector", snapshotId:"synthetic-sector", version:"synthetic-sector", asOf:"2026-02-03T16:00:00Z",
      lines:[line("market","market","market_sector","板块上涨 1.2%。","The sector rose 1.2%.")],
    }}) + "\n"}));
  let stale = false;
  const sector = {move:0.012, contribution:0.004, ranks:[], intraday:[], groups:[], holdings:[]};
  await page.route("**/api/backend/indices/global-sectors", route => route.fulfill({json:{
    phase:"completed", referenceDate:"2026-02-03", asOf:"2026-02-03T16:00:00Z",
    acwiMove:0.012, acwiLevel:1000, weightsAsOf:"2026-02-02", weightsStale:false, pricesStale:stale, rankSessions:[],
    sectors:[{...sector, gics:"45", name:"Information Technology", weight:0.3, indexCode:100}],
  }}));
  for (const isStale of [false, true]) {
    stale = isStale;
    await page.goto("/sectors?market=global&view=sectors&sector=45");
    await expect(page.locator(".mx-sector-detail")).toBeVisible();
    if (isMobile && !isStale) await expect(page.locator(".mx-reading-sheet")).toBeVisible();
    await assistantShortcut(page);
    if (!isStale) await expect(page.locator(".mx-assistant-opening .mx-reading-line")).toContainText("板块上涨 1.2%。");
    const composer = page.locator(".mx-assistant-composer textarea");
    await composer.fill("How is this market doing?");
    const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
    await composer.press("Enter");
    expect((await sent).postDataJSON().context).toEqual({page:"sectors", market:"global", timezone:expect.any(String)});
  }
});

test("Markets index charts send the same market context in local currency and GBP", async ({page}) => {
  await fixtures(page);
  const index = {id:"synthetic-index", name:"Synthetic Index", nameZh:"Synthetic Index", symbol:"^SYNT",
    scope:"us", kind:"index", currency:"USD", ranges:["1Y"], aliases:[], basis:"price"};
  await page.route("**/api/backend/indices/catalog", route => route.fulfill({json:[index]}));
  await page.route("**/api/backend/indices/synthetic-index/history?*", route => {
    const gbp = new URL(route.request().url()).searchParams.get("currency") === "GBP";
    return route.fulfill({json:{index, range:"1Y", currency:gbp ? "GBP" : "USD", state:"available", gaps:[],
      points:[{at:"2026-01-15T00:00:00Z", value:100}, {at:"2026-01-30T00:00:00Z", value:gbp ? 110 : 120}],
    }});
  });
  for (const currency of ["local", "GBP"]) {
    await page.goto("/sectors?market=us&index=synthetic-index&currency=" + currency);
    await expect(page.locator(".mx-index-history").getByRole("heading")).toHaveText("Synthetic Index");
    await expect(page.locator(".mx-index-history .mx-chart-readout-latest strong")).toHaveText(currency === "GBP" ? "110.00" : "120.00");
    await page.locator("[data-assistant-trigger]").click();
    const composer = page.locator(".mx-assistant-composer textarea");
    await composer.fill("How is this index doing?");
    const sent = page.waitForRequest(r => new URL(r.url()).pathname.endsWith("/assistant/chat"));
    await composer.press("Enter");
    expect((await sent).postDataJSON().context).toEqual({page:"sectors", market:"us", timezone:expect.any(String)});
  }
});

test("current-data recovery keeps expired observations on the original turn", async ({page}) => {
  await fixtures(page);
  const push = await holdNextChatStream(page, "synthetic-pruned");
  const retryIds: string[] = [];
  await page.route("**/api/backend/assistant/chat*", route => {
    const {context, messages} = route.request().postDataJSON();
    retryIds.push(messages[0].id);
    expect(context).toMatchObject({page:"analytics", scope:"isa", range:"3M"});
    if (retryIds.length === 1) {
      expect(context.snapshotId).toBe("synthetic-pruned");
      return route.fulfill({status:404, json:{detail:{code:"assistant_snapshot_missing"}}});
    }
    if (retryIds.length === 2) {
      expect(context).not.toHaveProperty("snapshotId");
      return route.fulfill({
        headers:{"content-type":"text/event-stream", "x-vercel-ai-ui-message-stream":"v1", "x-assistant-snapshot-id":"synthetic-current"},
        body:'data: {"type":"error","errorText":"assistant_unavailable"}\n\n',
      });
    }
    expect(context.snapshotId).toBe("synthetic-current");
    return route.fallback();
  });
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();
  const composer = page.getByRole("textbox", {name:"消息"});
  await composer.fill("What was the P&L?");
  await composer.press("Enter");
  const stop = page.getByRole("button", {name:"停止", exact:true});
  await expect(stop).toBeVisible();
  await push([
    {type:"start", messageId:"held"},
    {type:"tool-input-available", toolCallId:"p", toolName:"period_performance", input:{}},
    {type:"tool-output-available", toolCallId:"p", output:{evidence_id:"ev_old", status:"ok", scope:"isa",
      data:{period_pnl_gbp:88.88, window_start:"2026-11-12", window_end:"2026-11-13"}}},
    {type:"text-start", id:"t"},
    {type:"text-delta", id:"t", delta:"{{/data/period_pnl_gbp}} [ev_old]"},
    {type:"tool-input-available", toolCallId:"q", toolName:"portfolio_overview", input:{}},
  ]);
  await expect(page.locator(".mx-assistant-work")).toContainText("读取账户记录");
  await stop.click();
  const turns = page.locator(".mx-turn-assistant");
  const turn = turns.first();
  await turn.getByRole("button", {name:"重试", exact:true}).click();
  await expect(turn).toHaveAttribute("data-turn-status", "failed");
  await expect(turn.getByText("原始数据已不可用。", {exact:true})).toBeVisible();
  await expect(turn).toContainText("£88.88");
  await expect(turn.locator(".mx-assistant-turn-actions button")).toHaveCount(1);
  await turn.getByRole("button", {name:"按当前数据重试", exact:true}).click();
  await expect(turns).toHaveCount(2);
  const current = turns.nth(1);
  await expect(current).toHaveAttribute("data-turn-status", "failed");
  await expect(current).not.toContainText("£88.88");
  await expect(turn).toContainText("£88.88");
  await current.getByRole("button", {name:"重试", exact:true}).click();
  await expect(current).toHaveAttribute("data-turn-status", "completed");
  await expect(current).toContainText("£21.50");
  expect(retryIds[0]).not.toBe(retryIds[1]);
  expect(retryIds[1]).toBe(retryIds[2]);
});

for (const action of ["click", "Enter"]) {
  test(`releasing Stop after completion keeps the draft until a separate ${action}`, { tag: "@critical" }, async ({page}) => {
    await fixtures(page);
    const push = await holdNextChatStream(page);
    const requests = () => page.evaluate(() => (window as HeldChatPage).chatRequests);
    await page.goto("/analytics?scope=isa&range=3M");
    await page.locator("[data-assistant-trigger]").click();
    const input = page.locator(".mx-assistant-composer textarea");
    await input.fill("查看三个月净盈亏");
    await input.press("Enter");
    await push([
      {type:"start", messageId:"held"}, {type:"start-step"},
      {type:"tool-input-available", toolCallId:"p", toolName:"period_performance", input:{}},
      {type:"tool-output-available", toolCallId:"p", output:{evidence_id:"ev_period", status:"ok", scope:"isa",
        data:{period_pnl_gbp:21.5, window_start:"2026-11-12", window_end:"2026-11-13"}}},
      {type:"text-start", id:"t"},
      {type:"text-delta", id:"t", delta:"{{/data/period_pnl_gbp}} [ev_period]\n{{cash-flows}} [inference]"},
    ]);
    const draft = "保留下一条草稿";
    await input.fill(draft);
    await page.getByRole("button", {name:"停止", exact:true}).hover();
    await page.mouse.down();
    await push([{type:"text-end", id:"t"}, {type:"finish-step"}, {type:"finish", finishReason:"stop"}], true);
    const send = page.getByRole("button", {name:"发送", exact:true});
    await expect(page.locator(".mx-turn-assistant")).toHaveAttribute("data-turn-status", "completed");
    await expect(send).toBeEnabled();
    await send.evaluate(button => button.addEventListener("click", () => button.setAttribute("data-released", ""), {once:true}));
    await page.mouse.up();
    await expect(input).toHaveValue(draft);
    expect(await requests()).toBe(1);
    await expect(send).toHaveAttribute("data-released", "");

    if (action === "click") await send.click();
    else await input.press("Enter");
    await expect(input).toHaveValue("");
    await expect.poll(requests).toBe(2);
    await expect(page.locator(".mx-assistant-user-bubble").last()).toHaveText(draft);
  });
}

test("stop keeps a typed draft, preserves verified content, ignores late events and supports Retry", async ({page}) => {
  await fixtures(page);
  const push = await holdNextChatStream(page, "synthetic-original");
  let routeAttempt = 0;
  const retryContexts: unknown[] = [];
  await page.route("**/api/backend/assistant/chat*", route => {
    routeAttempt++;
    const body = route.request().postDataJSON();
    retryContexts.push(body.context);
    if (routeAttempt === 1) {
      return route.fulfill({status:429, json:{detail:{code:"provider_rate_limited"}}});
    }
    if (routeAttempt === 2) {
      const chunks = [
        {type:"start", messageId:"one-line"}, {type:"start-step"},
        {type:"tool-input-available", toolCallId:"p", toolName:"period_performance", input:{}},
        {type:"tool-output-available", toolCallId:"p", output:{evidence_id:"ev_new", status:"ok", scope:"isa",
          data:{period_pnl_gbp:99.99, window_start:"2026-11-12", window_end:"2026-11-13"}}},
        {type:"text-start", id:"t"}, {type:"text-delta", id:"t", delta:"{{/data/period_pnl_gbp}} [ev_new]"},
      ];
      return route.fulfill({
        headers:{"content-type":"text/event-stream", "x-vercel-ai-ui-message-stream":"v1"},
        body:chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join(""),
      });
    }
    return route.fallback();
  });

  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();
  const input = page.locator(".mx-assistant-composer textarea");
  await input.fill("查看 ISA 三个月净盈亏");
  await input.press("Enter");
  await expect(page.getByRole("button", {name:"停止", exact:true})).toBeVisible();

  await push([
    {type:"start", messageId:"held"},
    {type:"start-step"},
    {type:"tool-input-available", toolCallId:"p", toolName:"period_performance", input:{}},
    {type:"tool-output-available", toolCallId:"p", output:{evidence_id:"ev_period", status:"ok", scope:"isa",
      data:{period_pnl_gbp:21.5, window_start:"2026-11-12", window_end:"2026-11-13"}}},
    {type:"text-start", id:"t1"},
    {type:"text-delta", id:"t1", delta:"{{/data/period_pnl_gbp}} [ev_period]\n{{partial-token"},
    {type:"tool-input-available", toolCallId:"o", toolName:"portfolio_overview", input:{}},
  ]);

  await expect(page.locator(".mx-assistant-work")).toContainText("核对区间收益");
  await expect(page.locator(".mx-assistant-work")).toContainText("读取账户记录");
  await expect(page.locator(".mx-turn-assistant .mx-reading-line")).toHaveCount(0);

  await input.fill("下一条草稿不要被覆盖");
  await page.getByRole("button", {name:"停止", exact:true}).click();

  await push([
    {type:"text-delta", id:"t1", delta:"\nLATE_STREAM_CHUNK"},
    {type:"finish", finishReason:"stop"},
  ], true);

  await expect(input).toHaveValue("下一条草稿不要被覆盖");
  const turn = page.locator(".mx-turn-assistant").first();
  await expect(turn).toHaveAttribute("data-turn-status", "stopped");
  await expect(turn).toContainText("已停止");
  await expect(turn).toContainText("本期净盈亏 £21.50");
  await expect(turn).not.toContainText("LATE_STREAM_CHUNK");
  await expect(turn).not.toContainText("partial-token");
  await expect(page.locator("#mx-assistant-panel [data-assistant-announcement]")).toHaveText("已停止生成。");

  await turn.getByRole("button", {name:"重试", exact:true}).click();
  await expect(turn).toHaveAttribute("data-turn-status", "rate_limited");
  await expect(turn).toContainText("服务繁忙，稍后重试。");
  await expect(turn).toContainText("本期净盈亏 £21.50");
  await expect(input).toHaveValue("下一条草稿不要被覆盖");
  await expect(page.locator("#mx-assistant-panel [data-assistant-announcement]")).toHaveText("服务繁忙，稍后重试。");

  await turn.getByRole("button", {name:"重试", exact:true}).click();
  await expect(turn).toHaveAttribute("data-turn-status", "disconnected");
  await expect(turn).toContainText("本期净盈亏 £21.50");
  await expect(turn).not.toContainText("£99.99");

  await turn.getByRole("button", {name:"重试", exact:true}).click();
  await expect(turn).toHaveAttribute("data-turn-status", "completed");
  await expect(turn).toContainText("本期净盈亏 £21.50");
  await expect(input).toHaveValue("下一条草稿不要被覆盖");
  expect(retryContexts).toHaveLength(3);
  for (const ctx of retryContexts) {
    expect(ctx).toMatchObject({page:"analytics", scope:"isa", range:"3M", snapshotId:"synthetic-original"});
  }
});

test("visible step labels stream live and collapse into the work disclosure", async ({page}) => {
  await page.clock.install({ time: new Date("2026-11-13T18:00:00Z") });
  await fixtures(page);
  const push = await holdNextChatStream(page);

  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const input = page.locator(".mx-assistant-composer textarea");
  await input.fill("核对账户和区间收益");
  await input.press("Enter");
  await expect(page.getByRole("button", {name:"停止", exact:true})).toBeVisible();

  await push([
    {type:"start", messageId:"steps"},
    {type:"start-step"},
    {type:"tool-input-available", toolCallId:"s1", toolName:"portfolio_overview", input:{args:{scope:"broker_total"}}},
  ]);

  const liveWork = page.locator(".mx-assistant-work");
  await expect(liveWork).toContainText("读取账户记录");
  await expect(liveWork).toContainText("进行中");
  await expect(page.locator("#mx-assistant-panel")).not.toContainText("portfolio_overview");

  await push([
    {type:"tool-output-available", toolCallId:"s1", output:{evidence_id:"ev_ov", status:"ok",
      data:{total_value_gbp:1200}, bound_arguments:{scope:"broker_total",range:"1M",date:"2026-11-13"}}},
    {type:"tool-input-available", toolCallId:"s2", toolName:"period_performance", input:{}},
  ]);
  const completedStep = liveWork.locator("[data-step-status=complete]");
  await expect(completedStep.locator("small")).toContainText("1M · 11月13日 · 全部投资账户");
  await expect(completedStep.locator(".mx-assistant-step-status")).toHaveText(/已完成 · [\d.]+ 秒/);
  await expect(liveWork.locator("[data-step-status=running]")).toContainText("核对区间收益");

  await push([
    {type:"tool-output-available", toolCallId:"s2", output:{evidence_id:"ev_pp", status:"ok",
      data:{period_pnl_gbp:21.5, window_start:"2026-11-12", window_end:"2026-11-13"}}},
    {type:"tool-input-available", toolCallId:"s3", toolName:"compare_benchmarks", input:{}},
    {type:"tool-output-available", toolCallId:"s3", output:{evidence_id:"ev_bm", status:"unavailable"}},
  ]);
  await expect(liveWork.locator("[data-step-status=complete]")).toHaveCount(2);
  await expect(liveWork.locator("[data-step-status=unavailable]")).toContainText("对比基准回报");
  await expect(liveWork.locator("[data-step-status=unavailable]")).toContainText("暂不可用");

  await push([
    {type:"text-start", id:"t1"},
    {type:"text-delta", id:"t1", delta:"{{/data/period_pnl_gbp}} [ev_pp]\n{{cash-flows}} [inference]"},
    {type:"text-end", id:"t1"},
    {type:"finish-step"},
    {type:"finish", finishReason:"stop"},
  ], true);

  await expect(liveWork).toHaveCount(0);
  const disclosure = page.locator(".mx-turn-assistant details.mx-assistant-steps");
  await expect(disclosure).toBeVisible();
  await expect(disclosure).not.toHaveAttribute("open", "");
  await expect(disclosure.locator("summary")).toContainText("工作过程");
  await expect(page.locator(".mx-turn-assistant")).toContainText("本期净盈亏 £21.50");

  await disclosure.locator("summary").click();
  await expect(disclosure).toHaveAttribute("open", "");
  await expect(disclosure).toContainText("读取账户记录");
  await expect(disclosure).toContainText("核对区间收益");
  await expect(disclosure).toContainText("对比基准回报");
  await expect(disclosure).toContainText("已完成");
  await expect(disclosure).toContainText("暂不可用");
  await expect(page.locator("#mx-assistant-panel")).not.toContainText("period_performance");
  await expect(page.locator("#mx-assistant-panel")).not.toContainText("compare_benchmarks");
  await expect(page.locator("#mx-assistant-panel")).not.toContainText("period_pnl_gbp");
  expect((await new AxeBuilder({page}).include("#mx-assistant-panel").analyze()).violations).toEqual([]);
});

test("new conversations preserve each draft in history", async ({page}) => {
  await fixtures(page);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("First local draft");
  await panel.getByRole("button", {name:"新对话"}).click();
  await expect(composer).toHaveValue("");
  await composer.fill("Second local draft");
  await panel.getByRole("button", {name:"历史对话"}).click();
  await panel.getByRole("button", {name:"First local draft", exact:true}).click();
  await expect(composer).toHaveValue("First local draft");
  await panel.getByRole("button", {name:"历史对话"}).click();
  await panel.getByRole("button", {name:"Second local draft", exact:true}).click();
  await expect(composer).toHaveValue("Second local draft");
});

test("editing a question retains the old branch and its publication", async ({page}) => {
  await fixtures(page);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("First version");
  const first = page.waitForRequest(request => new URL(request.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  const original = (await first).postDataJSON();
  await expect(panel.locator(".mx-turn-assistant")).toHaveAttribute("data-turn-status", "completed");
  await panel.getByRole("button", {name:"编辑问题", exact:true}).focus();
  await page.keyboard.press("Enter");
  await expect(composer).toHaveValue("First version");
  await composer.fill("Second version");
  const second = page.waitForRequest(request => new URL(request.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  const edited = (await second).postDataJSON();
  expect(edited.messages[0].id).toBe(original.messages[0].id);
  expect(edited.context).toEqual(original.context);
  await expect(panel.getByRole("group", {name:"回复分支"})).toContainText("2/2");
  await panel.getByRole("button", {name:"上一分支"}).click();
  await expect(panel.locator(".mx-assistant-user-bubble")).toContainText("First version");
  await panel.getByRole("button", {name:"下一分支"}).click();
  await expect(panel.locator(".mx-assistant-user-bubble")).toContainText("Second version");
});

test("the platform shortcut leaves active search in control", async ({page}) => {
  await fixtures(page);
  await page.goto("/");
  const trigger = page.locator("[data-assistant-trigger]");
  const search = page.locator("[data-search-trigger]:visible");
  await search.click();
  const dialog = page.getByRole("dialog");
  await expect(dialog).toBeVisible();
  await assistantShortcut(page);
  await expect(trigger).toHaveAttribute("aria-expanded", "false");
  await expect(dialog).toBeVisible();
  await page.keyboard.press("Escape");
  await expect(search).toHaveAttribute("aria-expanded", "false");
  await assistantShortcut(page);
  await expect(trigger).toHaveAttribute("aria-expanded", "true");
});

test("a requested tool approval resumes the same bound turn", async ({page}) => {
  await fixtures(page);
  let continuation: unknown;
  await page.route("**/api/backend/assistant/chat*", route => {
    const body = route.request().postDataJSON();
    const approving = body.messages[0].role === "assistant";
    if (approving) continuation = body;
    const chunks = approving ? [
      {type:"start",messageId:"gate"}, {type:"start-step"},
      {type:"tool-output-available",toolCallId:"gated-call",output:{status:"ok",evidence_id:"ev_gate",
        data:{period_pnl_gbp:21.50, window_start:"2026-11-12", window_end:"2026-11-13"}}},
      {type:"text-start",id:"gate-answer"},
      {type:"text-delta",id:"gate-answer",delta:"{{/data/period_pnl_gbp}} [ev_gate]\n{{cash-flows}} [inference]"},
      {type:"text-end",id:"gate-answer"}, {type:"finish-step"}, {type:"finish",finishReason:"stop"},
    ] : [
      {type:"start",messageId:"gate"}, {type:"start-step"},
      {type:"tool-input-available",toolCallId:"gated-call",toolName:"period_performance",input:{}},
      {type:"tool-approval-request",toolCallId:"gated-call",approvalId:"synthetic-approval"},
      {type:"finish-step"}, {type:"finish",finishReason:"tool-calls"},
    ];
    return route.fulfill({
      headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1",
        ...(approving ? {} : {"x-assistant-snapshot-id":"bound-approval-batch"})},
      body:chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("") + "data: [DONE]\n\n",
    });
  });
  await page.goto("/analytics?scope=isa");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("核对区间收益");
  await composer.press("Enter");
  await panel.getByRole("button", {name:"确认",exact:true}).click();
  await expect(panel.locator(".mx-turn-assistant")).toHaveAttribute("data-turn-status","completed");
  await expect(panel.locator(".mx-turn-assistant")).toContainText("£21.50");
  expect(continuation).toMatchObject({context:{page:"analytics",scope:"isa",snapshotId:"bound-approval-batch"},messages:[{
    role:"assistant",parts:expect.arrayContaining([expect.objectContaining({
      state:"approval-responded",approval:{id:"synthetic-approval",approved:true},
    })]),
  }]});
});

test("closing MaxAI dismisses the holdings picker without changing the draft", async ({page}) => {
  await fixtures(page);
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("Keep this draft");
  await panel.getByRole("button", {name:"持仓",exact:true}).click();
  const picker = page.locator(".mx-assistant-holdings-popover");
  await expect(picker).toBeVisible();
  await assistantShortcut(page);
  await expect(picker).toBeHidden();
  await assistantShortcut(page);
  await expect(composer).toHaveValue("Keep this draft");
  await expect(picker).toBeHidden();
});

test("retrying an older failed question preserves the later verified answer and original batch", async ({page}) => {
  await fixtures(page);
  const contexts: Array<Record<string, unknown>> = [];
  await page.route("**/api/backend/assistant/chat*", route => {
    const {context} = route.request().postDataJSON();
    contexts.push(context);
    const chunks = contexts.length === 1 ? [
      {type:"start", messageId:"failed-old"}, {type:"error", errorText:"provider_rate_limited"},
    ] : [
      {type:"start", messageId:"attempt-" + contexts.length}, {type:"start-step"},
      {type:"tool-input-available", toolCallId:"p", toolName:"period_performance", input:{}},
      {type:"tool-output-available", toolCallId:"p", output:{status:"ok", evidence_id:"ev_period",
        data:{period_pnl_gbp:contexts.length === 2 ? 21.5 : 44.5, window_start:"2026-11-12", window_end:"2026-11-13"}}},
      {type:"text-start", id:"t"}, {type:"text-delta", id:"t", delta:"{{/data/period_pnl_gbp}} [ev_period]\n{{cash-flows}} [inference]"},
      {type:"text-end", id:"t"}, {type:"finish-step"}, {type:"finish", finishReason:"stop"},
    ];
    return route.fulfill({
      headers:{"content-type":"text/event-stream", "x-vercel-ai-ui-message-stream":"v1",
        "x-assistant-snapshot-id":contexts.length === 2 ? "newer-batch" : "original-batch"},
      body:chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("") + "data: [DONE]\n\n",
    });
  });
  await page.goto("/analytics?scope=isa&range=3M");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("Old scope question");
  await composer.press("Enter");
  const answers = panel.locator(".mx-turn-assistant");
  await expect(answers.first()).toHaveAttribute("data-turn-status","rate_limited");
  await composer.fill("Later verified question");
  await composer.press("Enter");
  await expect(answers.nth(1)).toContainText("£21.50");
  await answers.first().getByRole("button", {name:"重试", exact:true}).click();
  await expect(panel.locator(".mx-assistant-user-bubble")).toHaveText([
    "Old scope question", "Later verified question", "Old scope question",
  ]);
  await expect(answers.nth(1)).toContainText("£21.50");
  await expect(answers.nth(2)).toContainText("£44.50");
  expect(contexts[2]).toEqual({...contexts[0], snapshotId:"original-batch"});
});

test("text-end alone never publishes figures before final verification", async ({page}) => {
  await fixtures(page);
  const push = await holdNextChatStream(page);
  await page.goto("/analytics?scope=isa");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("Independently verified figures only");
  await composer.press("Enter");
  await push([
    {type:"start", messageId:"unverified-mixed"}, {type:"start-step"},
    {type:"tool-input-available", toolCallId:"p", toolName:"period_performance", input:{}},
    {type:"tool-output-available", toolCallId:"p", output:{status:"ok", evidence_id:"ev_period",
      data:{period_pnl_gbp:21.5, window_start:"2026-11-12", window_end:"2026-11-13"}}},
    {type:"text-start", id:"t"}, {type:"text-delta", id:"t", delta:"{{/data/period_pnl_gbp}} [ev_period]\nUnverified extra line"},
    {type:"text-end", id:"t"},
    {type:"tool-input-available", toolCallId:"b", toolName:"compare_benchmarks", input:{}},
  ]);
  await expect(panel.locator(".mx-assistant-work")).toContainText("对比基准");
  await expect(panel.getByRole("button", {name:"停止", exact:true})).toBeVisible();
  await expect(panel.locator(".mx-turn-assistant")).not.toContainText("£21.50");
  await push([{type:"finish-step"}, {type:"finish", finishReason:"stop"}], true);
  await expect(panel.locator(".mx-turn-assistant")).toHaveAttribute("data-turn-status","failed");
  await expect(panel.locator(".mx-turn-assistant")).not.toContainText("£21.50");
});

test("deleting a retained conversation uses its ID even if history is unavailable", async ({page}) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({status:503, json:{}}));
  const erased: string[] = [];
  await page.route("**/api/backend/assistant/conversations/*", route => {
    if (route.request().method() !== "DELETE") return route.fallback();
    erased.push(new URL(route.request().url()).pathname.split("/").at(-1)!);
    return route.fulfill({status:erased.length === 1 ? 503 : 404, json:{}});
  });
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  const composer = panel.getByRole("textbox", {name:"消息"});
  await composer.fill("Retained question");
  const sent = page.waitForRequest(request => new URL(request.url()).pathname.endsWith("/assistant/chat"));
  await composer.press("Enter");
  const {id} = (await sent).postDataJSON();
  await expect(panel.locator(".mx-turn-assistant")).toContainText("£21.50");
  await composer.fill("Retained draft");
  await panel.getByRole("button", {name:"历史对话"}).click();
  await expect(panel.getByRole("alert")).toContainText("无法读取历史对话");
  const deleteButton = panel.getByRole("button", {name:"删除对话 · Retained draft"});
  await deleteButton.click();
  const dialog = page.getByRole("alertdialog", {name:"删除对话"});
  await dialog.getByRole("button", {name:"删除", exact:true}).click();
  await expect(dialog.getByRole("alert")).toContainText("无法删除这段对话");
  expect(erased).toEqual([id]);
  await dialog.getByRole("button", {name:"取消", exact:true}).click();
  await deleteButton.click();
  await dialog.getByRole("button", {name:"删除", exact:true}).click();
  await expect(dialog).toBeHidden();
  await expect(deleteButton).toHaveCount(0);
  expect(erased).toEqual([id, id]);
});

for (const savedContext of [true, false]) {
  test("a restored tool approval expires visibly with " + (savedContext ? "saved context" : "no saved context"), async ({page}) => {
    await fixtures(page);
    await page.route("**/api/backend/assistant/conversations", route => route.fulfill({
      json:[{id:"pending-saved", title:"Saved pending approval"}],
    }));
    await page.route("**/api/backend/assistant/conversations/pending-saved", route => route.fulfill({json:{
      id:"pending-saved",
      messages:[
        {id:"pending-u", role:"user",
          ...(savedContext && {metadata:{turnContext:{page:"analytics", scope:"isa", range:"3M"}}}),
          parts:[{type:"text", text:"Saved tool question"}]},
        {id:"pending-a", role:"assistant", parts:[{type:"tool-period_performance", toolCallId:"pending-p",
          state:"approval-requested", input:{}, approval:{id:"saved-approval"}}]},
      ],
    }}));
    await page.goto("/analytics?scope=invest&range=1M");
    await page.locator("[data-assistant-trigger]").click();
    const panel = page.locator("#mx-assistant-panel");
    await panel.getByRole("button", {name:"历史对话"}).click();
    await panel.getByRole("button", {name:"Saved pending approval", exact:true}).click();
    await expect(panel.locator(".mx-turn-assistant")).toContainText("工具确认已过期");
    await expect(panel.getByRole("button", {name:"确认", exact:true})).toHaveCount(0);
    const turns = panel.locator(".mx-turn-user");
    const oldChip = turns.first().locator(".mx-assistant-turn-context");
    if (savedContext) await expect(oldChip).toHaveText("收益与风险 · ISA · 3M");
    else await expect(oldChip).toHaveCount(0);
    const sent = page.waitForRequest(request => new URL(request.url()).pathname.endsWith("/assistant/chat"));
    await panel.getByRole("button", {name:"按当前数据重试", exact:true}).click();
    const body = (await sent).postDataJSON();
    expect(body.context).toMatchObject({page:"analytics", scope:savedContext ? "isa" : "invest", range:savedContext ? "3M" : "1M"});
    expect(body.context.snapshotId).toBeUndefined();
    expect(body.messages[0]).toMatchObject({role:"user", parts:[{type:"text", text:"Saved tool question"}]});
    await expect(turns).toHaveCount(2);
    await expect(turns.last().locator(".mx-assistant-turn-context")).toHaveText(
      savedContext ? "收益与风险 · ISA · 3M" : "收益与风险 · 投资账户 · 1M",
    );
  });
}

test("a restored tool approval resumes with its saved context and batch", async ({page}) => {
  await fixtures(page);
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({
    json:[{id:"bound-saved", title:"Saved approval with batch"}],
  }));
  await page.route("**/api/backend/assistant/conversations/bound-saved", route => route.fulfill({json:{
    id:"bound-saved",
    messages:[
      {id:"saved-u", role:"user", metadata:{turnContext:{page:"analytics",scope:"isa",range:"3M",snapshotId:"saved-batch"}},
        parts:[{type:"text", text:"Check saved ISA records"}]},
      {id:"saved-a", role:"assistant", parts:[{type:"tool-period_performance", toolCallId:"saved-call",
        state:"approval-requested", input:{}, approval:{id:"saved-gate"}}]},
    ],
  }}));
  await page.route("**/api/backend/assistant/chat*", route => {
    const chunks = [
      {type:"start",messageId:"saved-a"}, {type:"start-step"},
      {type:"tool-output-denied",toolCallId:"saved-call"},
      {type:"finish-step"}, {type:"finish",finishReason:"stop"},
    ];
    return route.fulfill({
      headers:{"content-type":"text/event-stream","x-vercel-ai-ui-message-stream":"v1"},
      body:chunks.map(chunk => "data: " + JSON.stringify(chunk) + "\n\n").join("") + "data: [DONE]\n\n",
    });
  });
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  const panel = page.locator("#mx-assistant-panel");
  await panel.getByRole("button", {name:"历史对话"}).click();
  await panel.getByRole("button", {name:"Saved approval with batch", exact:true}).click();
  const sent = page.waitForRequest(request => new URL(request.url()).pathname.endsWith("/assistant/chat"));
  await panel.getByRole("button", {name:"拒绝", exact:true}).click();
  expect((await sent).postDataJSON()).toMatchObject({id:"bound-saved",
    context:{page:"analytics",scope:"isa",range:"3M",snapshotId:"saved-batch"},
    messages:[{id:"saved-a",role:"assistant",parts:[{state:"approval-responded",approval:{id:"saved-gate",approved:false}}]}],
  });
});

test("phone handoff keeps touch focus on Close and keyboard focus on the composer", async ({page}, info) => {
  test.skip(info.project.name !== "mobile", "Requires a touch surface.");
  await fixtures(page);
  await page.goto("/");
  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  const handoff = digest.locator(".mx-reading-actions button").first();
  await handoff.tap();
  const panel = page.locator("#mx-assistant-panel");
  const dismiss = panel.locator("[data-assistant-dismiss]");
  await expect(dismiss).toBeFocused();
  await dismiss.tap();
  await expect(panel).toBeHidden();
  await handoff.press("Enter");
  await expect(panel.getByRole("textbox", {name:"消息"})).toBeFocused();
});
test("citation previews expose verified data on hover, focus and touch", async ({page, isMobile}) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.goto("/");
  const digest = page.locator(".mx-digest");
  await digest.locator(".mx-digest-toggle").click();
  const external = digest.getByRole("button", {name:/^Calendar /});
  if (isMobile) await external.tap();
  else await external.hover();
  const preview = page.getByRole("dialog", {name:/Calendar event/});
  await expect(preview).toBeVisible({timeout:3000});
  const openRecord = preview.getByRole("link", {name:/Open record.*opens in a new tab/});
  await expect(openRecord).toHaveAttribute("href", "https://example.org/calendar");
  await expect(openRecord).toHaveAttribute("rel", "noreferrer");
  await expect(openRecord).toHaveAttribute("target", "_blank");
  await page.keyboard.press("Escape");
  await expect(preview).toBeHidden();

  await page.locator("[data-assistant-trigger]").click();
  const composer = page.getByRole("textbox", {name:"Message"});
  await composer.fill("Read the latest P&L");
  await composer.press("Enter");
  const answer = page.locator(".mx-turn-assistant");
  const citation = answer.getByRole("button", {name:/^Account.*Period performance/});
  const inference = answer.getByText("Inference", {exact:true});
  await expect(inference).toHaveCSS("text-decoration-line", "none");
  await expect(inference).not.toHaveAttribute("tabindex");
  if (isMobile) await citation.tap();
  else await citation.focus();
  const performance = page.getByRole("dialog", {name:/Period performance/});
  await expect(performance).toContainText("£21.50");
  await expect(performance).toContainText(/limited coverage/i);
  await expect(performance).toContainText("All investment accounts");
  await expect(performance).toContainText("12 Nov");
  if (!isMobile) {
    await page.keyboard.press("Tab");
    await expect(performance.getByRole("link")).toBeFocused();
  }
  await page.keyboard.press("Escape");
  await expect(performance).toBeHidden();
  await expect(citation).toBeFocused();
  await expect(composer).toBeVisible();
  if (isMobile) {
    await citation.tap();
    await expect(performance).toBeVisible();
    await citation.tap();
    await expect(performance).toBeHidden();
    await expect(page.getByRole("button", {name:"Close sidebar"})).toBeFocused();
  } else {
    await citation.press("Enter");
    await expect(performance).toBeVisible();
    await page.keyboard.press("Tab");
    await expect(performance.getByRole("link")).toBeFocused();
    await page.keyboard.press("Escape");
    await composer.focus();
    await expect(page.locator(".mx-citation-preview")).toHaveCount(0);
    await expect(composer).toBeFocused();
  }
});

test("a saved account citation shows only the retained balances and discloses expiry", async ({page}) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  const saved = "retained-invest";
  const current = "current-invest";
  let expired = false;
  await page.route("**/api/backend/dashboard/lens/overview?**", route => {
    const url = new URL(route.request().url());
    const historic = url.searchParams.get("runId") === saved;
    if (historic && expired) return route.fulfill({status:404,json:{detail:"snapshot not found"}});
    const data = backendFixture(url) as DashboardLens;
    const totalValueGbp = historic ? 21.5 : 9876.54;
    return route.fulfill({json:{...data, runId:historic ? saved : current,
      totalValueGbp: historic ? 321.5 : totalValueGbp,
      citedAccount:historic ? {scope:"invest",totalValueGbp,cashGbp:10,investedGbp:11.5,unrealizedPnlGbp:2} : undefined,
      accounts:data.accounts?.map(account => ({...account, realizedPnlGbp:historic ? 0 : account.realizedPnlGbp,
        totalValueGbp:historic && account.code !== "A" ? 300 : totalValueGbp}))}});
  });
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json:[{id:"saved-balances", title:"Saved balances"}]}));
  await page.route("**/api/backend/assistant/conversations/saved-balances", route => route.fulfill({json:{messages:[
    {id:"question",role:"user",parts:[{type:"text",text:"What was my Invest balance?"}]},
    {id:"answer",role:"assistant",parts:[
      {type:"dynamic-tool",toolName:"portfolio_overview",toolCallId:"account",state:"output-available",
        input:{},output:{evidence_id:"ev_balance",status:"partial",snapshot_id:saved,scope:"invest",
          data:{total_value_gbp:21.5,realized_pnl_gbp:null}}},
      {type:"text",text:"{{/data/total_value_gbp}} [ev_balance]\n{{cash-flows}} [inference]"},
    ]},
  ]}}));
  await page.goto("/");
  const main = page.locator("#main-content");
  await expect(main.locator(".mx-overview-totals")).toContainText("£9,876.54");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button",{name:"Conversation history"}).click();
  await page.getByRole("button",{name:"Saved balances",exact:true}).click();
  const source = page.locator(".mx-turn-assistant").getByRole("button",{name:/^Account .*Invest/});
  const link = await previewCitation(page, source);
  await expect(page.locator(".mx-citation-preview[data-open]")).toContainText("£21.50");
  await expect(page.locator(".mx-citation-preview[data-open]")).not.toContainText("£0.00");
  await link.click();
  await expect(main).toContainText("£21.50", {timeout:3000});
  await expect(main.getByText("Realised P&L", {exact:true})).toHaveCount(0);
  await expect(main).not.toContainText("£9,876.54");
  await expect(main).not.toContainText("£321.50");
  await expect(main.locator("[data-cited-account]")).toBeFocused();
  await expect(page).toHaveURL(url => url.searchParams.get("snapshotId") === saved &&
    url.searchParams.get("scope") === "invest");

  if (!(await source.isVisible())) await page.locator("[data-assistant-trigger]").click();
  await (await previewCitation(page, source)).click();
  await expect(main.locator("[data-cited-account]")).toBeFocused({timeout:3000});

  expired = true;
  const begin = Date.now();
  const log = (phase: string, more = "") => console.log("RELOAD", Date.now() - begin, phase, more);
  page.on("pageerror", error => log("exception", error.name));
  page.on("requestfailed", req => log("failed", req.resourceType()));
  page.on("framenavigated", frame => { if (frame === page.mainFrame()) log("document"); });
  page.on("response", res => {
    const url = new URL(res.url());
    if (url.pathname.endsWith("/dashboard/lens/overview")) log("overview", String(res.status()) + " retained=" + String(url.searchParams.get("runId") === saved));
  });
  const probe = () => page.evaluate(() => JSON.stringify({
    en: document.documentElement.dataset.locale === "en",
    stored: localStorage.getItem("trading_max-locale") === "en",
    ready: document.readyState,
    hasStatus: !!document.querySelector("[data-cited-account][role=status]"),
    scripts: performance.getEntriesByType("resource").filter(x => x.name.includes(".js")).length
  })).catch(() => "page unavailable");
  await page.reload();
  log("reload", await probe());
  try {
    await expect(main).toContainText("Cited publication unavailable");
    await expect(main).not.toContainText("£9,876.54");
    await expect(main).not.toContainText("£21.50");
  } finally {
    log("result", await probe());
  }
});

test("a saved research field reports unavailable inside its preview without opening live data", async ({page}) => {
  await fixtures(page);
  await page.addInitScript(() => localStorage.setItem("trading_max-locale", "en"));
  await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json:[{id:"saved-research",title:"Saved research"}]}));
  await page.route("**/api/backend/assistant/conversations/saved-research", route => route.fulfill({json:{messages:[
    {id:"question",role:"user",parts:[{type:"text",text:"What was the technical score?"}]},
    {id:"answer",role:"assistant",parts:[
      {type:"dynamic-tool",toolName:"read_research_lens",toolCallId:"research",state:"output-available",
        input:{ticker:"SYNT",lens:"technical"},output:{evidence_id:"ev_research",status:"ok",snapshot_id:"old-research",
          data:{ticker:"SYNT",items:[{dataset:"technical",path:"/technical_score",value:27}]}}},
      {type:"text",text:"{{/data/items/0/value}} [ev_research]\n{{insufficient-evidence}} [inference]"},
    ]},
  ]}}));
  await page.goto("/");
  await page.locator("[data-assistant-trigger]").click();
  await page.getByRole("button",{name:"Conversation history"}).click();
  await page.getByRole("button",{name:"Saved research",exact:true}).click();
  await page.locator(".mx-turn-assistant").getByRole("button",{name:/^Technicals /}).click();
  const preview = page.locator(".mx-citation-preview[data-open]");
  await expect(preview).toContainText("Technical score 27");
  await preview.getByText("Open record",{exact:true}).click();
  await expect(preview.getByRole("status")).toHaveText("Cited record unavailable");
  await expect(page).toHaveURL(url => url.pathname === "/");
});

for (const [locale, word, open, metrics] of [
  ["zh", "账户", "打开记录", ["本期净盈亏", "净流入"]],
  ["en", "Account", "Open record", ["Period net P&L", "Net contributions"]],
] as const) {
  test(`money citation names identify each field in ${locale}`, async ({page}) => {
    await fixtures(page);
    await page.addInitScript(language => localStorage.setItem("trading_max-locale", language),locale);
    await page.route("**/api/backend/assistant/conversations", route => route.fulfill({json:[{id:"saved-money",title:"Saved money"}]}));
    await page.route("**/api/backend/assistant/conversations/saved-money", route => route.fulfill({json:{messages:[
      {id:"question",role:"user",parts:[{type:"text",text:"What was the P&L and contribution?"}]},
      {id:"answer",role:"assistant",parts:[
        {type:"dynamic-tool",toolName:"period_performance",toolCallId:"money",state:"output-available",input:{},
          output:{evidence_id:"ev_money",status:"ok",snapshot_id:"pinned-money",scope:"isa",
            data:{period_pnl_gbp:20,net_contributions_gbp:120,range:"1W",window_start:"2026-01-26",window_end:"2026-01-30"}}},
        {type:"text",text:"{{/data/period_pnl_gbp}} [ev_money]\n{{/data/net_contributions_gbp}} [ev_money]"},
      ]},
    ]}}));
    await page.goto("/");
    await page.locator("[data-assistant-trigger]").click();
    await page.getByRole("button",{name:locale === "zh" ? "历史对话" : "Conversation history"}).click();
    await page.getByRole("button",{name:"Saved money",exact:true}).click();
    const sources = page.locator(".mx-turn-assistant").getByRole("button",{name:new RegExp("^" + word + " ")});
    await expect(sources).toHaveCount(metrics.length);
    for (const [index, metric] of metrics.entries()) {
      await expect(sources.nth(index)).toHaveAccessibleName(new RegExp("^" + word + ".*" + metric),{timeout:3000});
      await expect(await previewCitation(page, sources.nth(index))).toHaveAccessibleName(new RegExp("^" + open + ".*" + metric));
      await dismissCitation(page);
    }
  });
}
