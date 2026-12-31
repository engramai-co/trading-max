import {test,expect} from "@playwright/test";
import {readFile} from "node:fs/promises";
const variants:Record<string,[string,number]>={"export en 100": ["en", 100], "export en 200": ["en", 200], "export zh 100": ["zh", 100], "export zh 200": ["zh", 200]};
for(const [name,[locale,font]] of Object.entries(variants)){
 test(name, async({page})=>{
  const en=locale==="en";
  const label=en?"Period drawdown":"期间回撤";
  const more=en?"More chart actions":"更多图表操作";
  await page.setViewportSize({width:320,height:844});
  await page.addInitScript(lang=>localStorage.setItem("trading_max-locale",lang),locale);
  await page.emulateMedia({reducedMotion:"reduce"});
  await page.goto("/analytics?view=returns");
  const title=page.locator(".mx-plot > [data-chart-heading]");
  await expect(title).toHaveText(label);
  await page.addStyleTag({content:":root{font-size:"+font+"%!important}"});
  await page.evaluate(()=>document.fonts.ready.then(()=>true));
  await expect(title).toHaveCSS("font-size",font===100?"12px":"24px");
  const dims=await title.evaluate((n:HTMLElement)=>[n.offsetTop,n.offsetHeight]);
  const observed=await page.evaluateHandle((label)=>{
    const rows:number[][]=[];
    const ctx=CanvasRenderingContext2D.prototype;
    const orig=ctx.fillText;
    ctx.fillText=function(this:CanvasRenderingContext2D,...args: Parameters<CanvasRenderingContext2D['fillText']>){
      if(args[0]!==label||this.textBaseline!=="top"||this.canvas.width<640)return orig.apply(this,args);
      const y=args[2], w=this.canvas.width;
      const before=this.getImageData(0,y-12,w,62).data;
      orig.apply(this,args);
      const after=this.getImageData(0,y-12,w,62).data;
      let left=w,right=0,low=62,high=0;
      for(let i=0;i<after.length;i+=4){
        if(before[i]===after[i]&&before[i+1]===after[i+1]&&before[i+2]===after[i+2])continue;
        const x=i/4%w,dy=Math.floor(i/4/w);
        left=Math.min(left,x);right=Math.max(right,x);low=Math.min(low,dy);high=Math.max(high,dy);
      }
      rows.push([w,left,right,low-12,high-12]);
    }
    return rows;
  },label);
  const panel=title.locator('xpath=ancestor::*[.//button[@aria-label="'+more+'"]][1]');
  await panel.getByRole('button',{name:more}).first().click();
  const ready=page.waitForEvent('download');
  await page.getByRole("menuitem",{name:en?"Export PNG":"导出 PNG"}).click();
  const bytes=await readFile(await (await ready).path());
  expect(bytes.subarray(1,4).toString()).toBe("PNG");
  const changes=await observed.jsonValue();
  console.log("PNG CHECK",name,JSON.stringify({dims,changes,width:bytes.readUInt32BE(16)}));
  expect(changes).toHaveLength(1);
  const [w,l,r,a,b]=changes[0];
  expect(w).toBe(bytes.readUInt32BE(16));
  expect(l).toBeLessThan(r);expect(r).toBeLessThan(w-1);
  expect(dims[0]+a/2).toBeGreaterThan(242);expect(dims[0]+b/2).toBeLessThan(292);
  expect(dims[0]+dims[1]).toBe(280);
 });
}
