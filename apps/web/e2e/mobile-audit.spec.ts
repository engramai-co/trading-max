import { expect, test } from "@playwright/test";
const contexts: Record<string,[string,string,string]>={"overview en": ["/", ".mx-overview-lead-label", "en"], "overview zh": ["/", ".mx-overview-lead-label", "zh"], "holdings en": ["/holdings", ".mx-holdings-summary", "en"], "holdings zh": ["/holdings", ".mx-holdings-summary", "zh"], "returns en": ["/analytics?view=returns", "[data-chart-heading]", "en"], "returns zh": ["/analytics?view=returns", "[data-chart-heading]", "zh"], "review en": ["/review?account=A", ".mx-review-money dd", "en"], "review zh": ["/review?account=A", ".mx-review-money dd", "zh"], "accounts en": ["/settings?tab=accounts", ".mx-settings-page button", "en"], "accounts zh": ["/settings?tab=accounts", ".mx-settings-page button", "zh"], "automation en": ["/settings?tab=automation", ".mx-settings-page button", "en"], "automation zh": ["/settings?tab=automation", ".mx-settings-page button", "zh"], "models en": ["/settings?tab=models", ".mx-settings-page button", "en"], "models zh": ["/settings?tab=models", ".mx-settings-page button", "zh"], "markets en": ["/sectors?market=global", ".mx-global-row", "en"], "markets zh": ["/sectors?market=global", ".mx-global-row", "zh"]};
for(const [title,[path,selector,locale]] of Object.entries(contexts)){
  test(title,async({page})=>{
    await page.addInitScript(language=>localStorage.setItem("trading_max-locale",language),locale);
    await page.setViewportSize({width:320,height:844});
    await page.goto(path);
    await expect(page.locator(selector).first()).toBeVisible();
    await page.addStyleTag({content:":root {font-size:200%!important}"});
    await page.evaluate(()=>document.fonts.ready.then(()=>true));
    await page.evaluate(()=>new Promise<void>(done=>requestAnimationFrame(()=>requestAnimationFrame(()=>done()))));
    const check=await page.evaluate(()=>{
      const width=document.documentElement.clientWidth;
      const clips=[];
      const controls=Array.from(document.querySelectorAll<HTMLElement>('button,a,[role="button"],[role="tab"],summary,label'));
      for (const e of controls) {
        const r=e.getBoundingClientRect();
        if(r.width<=1||r.height<=1||!e.innerText?.trim()||e.closest("svg,[inert]")) continue;
        const style=getComputedStyle(e);
        if(style.visibility==="hidden")continue;
        const boxes=[];
        const walker=document.createTreeWalker(e,NodeFilter.SHOW_TEXT);
        for(let n=walker.nextNode();n;n=walker.nextNode()){
          if(!n.textContent?.trim()||n.parentElement?.closest(".sr-only,svg"))continue;
          const range=document.createRange();
          range.selectNodeContents(n);
          for(const box of range.getClientRects())if(box.width>1&&box.height>1)boxes.push(box);
        }
        if(!boxes.length) continue;
        const outside=Math.max(0,...boxes.map(b=>Math.max(r.left-b.left,b.right-r.right,r.top-b.top,b.bottom-r.bottom)));
        let rail=false;
        for(let p=e.parentElement;p;p=p.parentElement){
          if(["scroll","auto"].includes(getComputedStyle(p).overflowX)&&p.scrollWidth>p.clientWidth+2){rail=true;break}
        }
        const viewport=rail?0:Math.max(0,...boxes.map(b=>Math.max(-b.left,b.right-width)));
        if(viewport>2||outside>3||e.scrollWidth>e.clientWidth+3&&e.clientWidth>0){
          const sig=e.closest('[class*="mx-"]')?.getAttribute("class")?.split(" ").find(c=>c.startsWith("mx-"));
          clips.push([e.tagName,sig,e.innerText.trim().replace(/[0-9]/g,"n").slice(0,22),...([r.width,r.height,viewport,outside,e.scrollWidth-e.clientWidth].map(Math.round)),rail]);
        }
      }
      return {root:parseFloat(getComputedStyle(document.documentElement).fontSize),overflow:document.documentElement.scrollWidth-width,controls:controls.length,clips:clips.slice(0,18)};
    });
    console.log("SYNTHETIC size",title,JSON.stringify(check));
    expect(check.root).toEqual(32);
    expect(check.overflow).toBeLessThanOrEqual(1);
  });
}
