import { chromium } from "playwright";
import { expect } from "playwright/test";
import { dirname, join } from "node:path";
import { writeFile } from "node:fs/promises";
import { configureChromiumTemporaryDirectory } from "./chromium-temporary-directory.mjs";

const fixture = JSON.parse(process.env.BACKYARD_BROWSER_FIXTURE);
const base = process.env.BACKYARD_BROWSER_BASE_URL;
const output = process.env.BACKYARD_BROWSER_RESULT_PATH;
const artifact = name => join(dirname(output), name);
const release = await configureChromiumTemporaryDirectory(process.env.BACKYARD_BROWSER_RUNTIME_PATH);
const result = { phase: "startup", errors: [], requests: [], failures: [], receipts: [] };
const headed = !!process.env.DISPLAY;
let browser, page;
const phase = value => { result.phase = value; console.log(value); };
try {
  browser = await chromium.launch({
    executablePath: process.env.PLAYWRIGHT_CHROMIUM_EXECUTABLE_PATH, headless: !headed,
    args: ["--no-sandbox", "--disable-dev-shm-usage", "--window-position=0,0", "--window-size=1600,1060",
      "--remote-debugging-port=" + fixture.cdp_port],
  });
  let lastDirectoryEvent = 0;
  const client = async name => {
    const context = await browser.newContext({ viewport: { width: 1560, height: 940 }, permissions: ["clipboard-read", "clipboard-write"] });
    await context.addCookies(fixture.cookies);
    const tab = await context.newPage();
    tab.setDefaultTimeout(10000);
    tab.on("pageerror", error => result.errors.push(String(error)));
    tab.on("request", request => {
      const path = new URL(request.url()).pathname;
      if (name === "initiator" && path.endsWith("/workspace/files")) lastDirectoryEvent = performance.now();
      if (request.method() === "POST" && /\/files\/(copy|relocations)$/.test(path)) {
        (result.fileIntents ??= []).push(request.postDataJSON().intent.client_operation_id);
      }
      if (path.startsWith("/api/")) result.requests.push({ name, path, method: request.method(), phase: result.phase });
    });
    tab.on("response", async response => {
      const path = new URL(response.url()).pathname;
      if (!path.startsWith("/api/")) return;
      if (name === "initiator" && path.endsWith("/workspace/files")) lastDirectoryEvent = performance.now();
      if (response.ok() && (path.includes("/session-catalog/breadcrumb/") || path.includes("/session-catalog/children"))) {
        const phase = result.phase;
        const {data} = await response.json().catch(() => ({}));
        if (data) (result.revisions ??= []).push({phase, name, source:data.sync.source, revision:data.catalog_revision,
          items:data.items.slice(0,6).map(item=>[item.name,item.node_revision])});
      }
      if (response.status() >= 400) result.failures.push([path, response.status(), response.headers()["x-request-id"]]);
      if (path.endsWith("operations:enqueue") || response.status() === 202) {
        result.receipts.push({ name, path, time: performance.now(), requestId: response.headers()["x-request-id"] });
      }
    });
    await tab.goto(base, {waitUntil:"domcontentloaded"});
    await tab.waitForFunction(() => performance.getEntriesByName("code/didRestoreEditors", "mark").length > 0, null, {timeout:30000});
    const root = tab.getByTestId("workspace-navigation-root-drop-target");
    await root.waitFor({timeout:30000});
    const toggle = root.locator('[data-testid^="workspace-node-"] .session-resource-expand-toggle').first();
    if (await toggle.getAttribute("aria-expanded") === "false") await toggle.click();
    return tab;
  };
  page = await client("initiator");
  const [a,b,c,d,e] = fixture.sessions;
  const session = (id, tab = page) => tab.locator('[data-testid^="catalog-node-"][data-testid$="-' + id + '"]');
  const choose = (id, modifiers=["Control"]) => session(id).locator(".session-resource-main-action").click({modifiers});
  const selected = tab => tab.locator('.session-resource-row[data-selected]');
  const menu = name => page.getByRole("menuitem", {name, exact:true});
  const command = (id, ...args) => page.evaluate(({id,args}) => globalThis.workbench.commands.executeCommand(id,...args), {id,args});
  const observer = await client("observer");
  await session(a, observer).waitFor();
  await page.bringToFront();
  phase("selection");
  await choose(a);
  await choose(c, ["Shift"]);
  await expect(selected(page)).toHaveCount(3);
  await expect(selected(observer)).toHaveCount(0);
  await expect(page.locator(".backyard-thread")).toHaveCount(0);
  await session(a).click({button:"right"});
  await menu("复制标题和 URI").click();
  result.references = await page.evaluate(() => navigator.clipboard.readText());
  expect(result.references.split("\n").map(line => line.split("/").at(-1))).toEqual([a,b,c]);
  const x11 = (...args) => {
    const run = Bun.spawnSync(["xdotool", ...args.map(String)]);
    expect(run.exitCode, run.stderr.toString()).toBe(0);
  };
  const drag = async (from, to, {copy=false, badge, hover=false, cancel=false, edge=0.5}={}) => {
    await from.scrollIntoViewIfNeeded();
    const f = await from.boundingBox();
    const target = await to.boundingBox();
    const x = target.x + target.width * 0.55, y = target.y + target.height * edge;
    const native = badge && headed && process.platform === "linux";
    if (native) {
      // Playwright 的 CDP 拖动不经过桌面合成器，拖影验证用隔离 X11 的真实指针。
      await page.evaluate(() => { window.addEventListener("mousemove", e => {
        window.__treeOffset = [e.screenX - e.clientX, e.screenY - e.clientY];
      }, {once:true}); });
      x11("mousemove",650,580,"mousemove",670,590);
      await page.waitForFunction(() => window.__treeOffset !== undefined);
      const [dx,dy] = await page.evaluate(() => { const offset=window.__treeOffset; delete window.__treeOffset; return offset; });
      result.screenOffset = [dx,dy];
      x11("mousemove",Math.round(dx+f.x+f.width*0.4),Math.round(dy+f.y+f.height*0.5),"mousedown",1,
        "sleep",0.07,"mousemove_relative",12,0,"sleep",0.12,"mousemove",Math.round(dx+x),Math.round(dy+y),
        "sleep",0.1,...(copy ? ["keydown","ctrl"] : []),"mousemove_relative",1,0,"sleep",0.15);
    } else {
    await page.mouse.move(f.x+f.width*0.4,f.y+f.height*0.5);
    await page.mouse.down();
    await page.mouse.move(x,y,{steps:18});
    if (copy) await page.keyboard.down("Control");
    await page.mouse.move(x+1,y);
    }
    if (hover) {
      const start = result.requests.length;
      await page.waitForTimeout(820);
      result.hoverRequests = result.requests.slice(start).filter(item => item.name === "initiator");
      expect(result.hoverRequests).toEqual([]);
    }
    if (native) {
      const capture = Bun.spawn(["ffmpeg","-v","error","-f","x11grab","-video_size","1600x1060","-i",process.env.DISPLAY,
        "-frames:v","1","-threads","1",artifact(badge+".png")], {stderr:"pipe"});
      expect(await capture.exited, await new Response(capture.stderr).text()).toBe(0);
      x11(...(cancel ? ["key","Escape"] : []),"mouseup",1,"sleep",0.2,...(copy ? ["keyup","ctrl"] : []));
      return;
    }
    if (cancel) await page.keyboard.press("Escape");
    await page.mouse.up();
    if (copy) await page.keyboard.up("Control");
  };
  phase("three-session-drag");
  await drag(session(a),session(e),{badge:"sessions-three",hover:true,cancel:true});
  await expect(selected(page)).toHaveCount(3);
  phase("cancel-actions");
  const noWrite = result.receipts.length;
  await drag(session(d),session(e),{badge:"session-one",cancel:true});
  await drag(session(a),session(b),{cancel:true});
  await session(b).click({button:"right"});
  await menu("永久删除会话").click();
  await expect(page.getByRole("dialog")).toContainText("已归档");
  await page.getByRole("button",{name:"取消",exact:true}).click();
  await session(b).click({button:"right"});
  await menu("移动到…").click();
  const destination = page.getByRole("dialog");
  await destination.getByRole("searchbox").fill("00 Tree E");
  await destination.getByRole("button",{name:/00 Tree E/}).first().click();
  await expect(destination.getByRole("radio",{name:"插到之后"})).toBeEnabled();
  await destination.getByRole("button",{name:"取消",exact:true}).click();
  expect(result.receipts).toHaveLength(noWrite);
  phase("insert-and-undo");
  const before = result.receipts.length;
  const start = performance.now();
  await drag(session(a),session(e),{edge:0.88});
  const order = tab => tab.locator('[data-testid^="catalog-node-"] .session-resource-label').allTextContents();
  await expect.poll(() => order(observer),{timeout:12000}).toEqual(["00 Tree D","00 Tree E","00 Tree A","00 Tree B","00 Tree C"]);
  await expect.poll(() => order(page),{timeout:12000}).toEqual(["00 Tree D","00 Tree E","00 Tree A","00 Tree B","00 Tree C"]);
  result.batch = {accepted:result.receipts[before]?.time-start,visible:performance.now()-start};
  expect(result.receipts.length-before).toBe(1);
  await observer.context().setOffline(true);
  await expect.poll(() => observer.evaluate(() => navigator.onLine)).toBe(false);
  await session(b).press("Control+z");
  await expect.poll(() => order(page)).toEqual(["00 Tree A","00 Tree B","00 Tree C","00 Tree D","00 Tree E"]);
  await observer.context().setOffline(false);
  await expect.poll(() => order(observer),{timeout:20000}).toEqual(["00 Tree A","00 Tree B","00 Tree C","00 Tree D","00 Tree E"]);
  phase("open-thread");
  const opened = performance.now();
  await session(d).locator(".session-resource-main-action").dblclick();
  const thread = page.locator('section.backyard-thread[data-session-id="'+d+'"]');
  const composer = thread.locator('textarea[data-accept-attachments]');
  await composer.waitFor();
  await expect(composer).toBeEditable();
  result.composerMs = performance.now()-opened;
  await composer.fill("draft-before ");
  await composer.evaluate(element => {
    const files = new DataTransfer();
    files.items.add(new File(["original attachment"],"tree-draft.txt",{type:"text/plain"}));
    element.dispatchEvent(new DragEvent("drop",{bubbles:true,cancelable:true,dataTransfer:files}));
  });
  const attachment = thread.locator(".composer-attachment-name");
  await expect(attachment).toHaveText("tree-draft.txt");
  await expect(thread.locator(".composer-attachment [role=progressbar]")).toHaveCount(0);
  await choose(a); await choose(c,["Shift"]);
  await drag(session(a),composer);
  await expect(composer).toHaveValue(new RegExp("draft-before.*"+a+".*"+b+".*"+c,"s"));
  await expect(attachment).toHaveText("tree-draft.txt");
  phase("files");
  const toggle = thread.getByRole("button",{name:"切换会话资源",exact:true});
  if (await toggle.getAttribute("aria-expanded") !== "true") await toggle.click();
  await thread.getByRole("tab",{name:"文件",exact:true}).click();
  const tree = thread.locator(".files-tree-root");
  const file = (name,root=tree) => root.locator('[data-file-uri$="/'+name+'"]').first();
  await file("00-tree").click();
  const rows = [0,1,2].map(i => file("row-00"+i+".txt"));
  await rows[0].click({modifiers:["Control"]});
  await rows[2].click({modifiers:["Shift"]});
  await expect(tree.locator("[data-selected]")).toHaveCount(3);
  await drag(rows[0],file("target"),{copy:true,badge:"files-three",cancel:true});
  expect(result.requests.some(entry => entry.path.endsWith("/placements/preview"))).toBe(false);
  await drag(rows[0],file("target"),{copy:true});
  await expect(thread.locator(".tree-file-results summary")).toContainText("3/3",{timeout:18000});
  if (await file("target").getAttribute("aria-expanded") !== "true") await file("target").click();
  await file("target/row-002.txt").waitFor();
  const section = page.getByRole("button",{name:"文件部分",exact:true});
  if (await section.getAttribute("aria-expanded") !== "true") await section.click();
  const left = page.locator(".browse-workspace-files");
  for (const name of ["00-tree","target"]) if (await file(name,left).getAttribute("aria-expanded") !== "true") await file(name,left).click();
  await file("target/row-002.txt",left).waitFor();
  await page.screenshot({path:artifact("two-trees.png")});
  phase("file-conflicts");
  // 已有三个同名文件，跳过不写，再用同类选择保留两者。
  const original = n => tree.locator('[data-file-uri$="/00-tree/row-00'+n+'.txt"]');
  await drag(original(0),file("target"),{copy:true});
  const conflict = page.getByRole("dialog");
  await conflict.getByRole("checkbox").check();
  await conflict.getByRole("button",{name:"跳过"}).click();
  await expect(thread.locator(".tree-file-results summary")).toContainText("0/3");
  await drag(original(0),file("target"),{copy:true});
  await conflict.getByRole("checkbox").check();
  await conflict.getByRole("button",{name:/保留两者/}).click();
  await expect(thread.locator(".tree-file-results summary")).toContainText("3/3",{timeout:18000});
  phase("move-and-undo");
  await drag(original(3),file("target"));
  await file("target/row-003.txt").waitFor();
  await file("target/row-003.txt").press("Control+z");
  await original(3).waitFor();
  await expect(file("target/row-003.txt")).toHaveCount(0);
  expect(result.fileIntents).toHaveLength(8);
  expect(new Set(result.fileIntents).size).toBe(8);
  await expect(file("target/row-003.txt",left)).toHaveCount(0);
  await file("target/row-002.txt").waitFor();
  await file("target/row-002.txt",left).waitFor();
  // 等待两处树完成相同目录的版本回读，再测热分支。折叠时仍过期的分支应当逐出。
  await expect.poll(()=>performance.now()-lastDirectoryEvent).toBeGreaterThan(650);
  phase("hot-hover");
  if (await file("target").getAttribute("aria-expanded")==="true") await file("target").click();
  await expect(file("target/row-002.txt")).toHaveCount(0);
  await page.waitForTimeout(350);
  const scroll = tree.locator(".files-tree-virtualized");
  const f = await original(4).boundingBox(), hot = await file("target").boundingBox();
  const realDrag = headed && process.platform === "linux";
  const offset = result.screenOffset;
  await original(4).evaluate(element => {
    window.__dragEvents = [];
    for (const name of ["dragstart","dragend","drop","dragleave","mouseup","keydown"]) {
      const note = e => window.__dragEvents.push([name,e.target.isConnected,e.key,performance.now()]);
      document.addEventListener(name,note,true);
      if (name==="dragend") element.addEventListener(name,note,{once:true});
    }

  });
  const move = (x,y) => x11("mousemove",Math.round(x+offset[0]),Math.round(y+offset[1]));
  if (realDrag) {
    move(f.x+80,f.y+10);
    x11("mousedown",1,"sleep",0.08,"mousemove_relative",14,0,"sleep",0.12);
    move(hot.x+86,hot.y+10);
  } else {
    await page.mouse.move(f.x+80,f.y+10);
    await page.mouse.down();
    await page.mouse.move(hot.x+85,hot.y+10,{steps:14});
    await page.mouse.move(hot.x+86,hot.y+10);
  }
  const beforeHover = result.requests.length;
  await expect(file("target/row-002.txt")).toBeVisible({timeout:3500});
  const edge = await scroll.boundingBox();
  if (realDrag) move(edge.x+80,edge.y+edge.height-8);
  else {
    // CDP 的合成拖动不会结束 Chromium 在最外沿触发的原生滚动。取树内 24px 热区内侧。
    await page.mouse.move(edge.x+78,edge.y+edge.height-22,{steps:15});
    await page.mouse.move(edge.x+80,edge.y+edge.height-22);
  }
  await expect.poll(() => scroll.evaluate(node=>node.scrollTop),{timeout:3500}).toBeGreaterThan(480);
  if (realDrag) x11("key","Escape","sleep",0.1,"mouseup",1);
  else { await page.keyboard.press("Escape"); await page.mouse.up(); }
  result.dragEnd = await page.evaluate(()=>window.__dragEvents.slice(-10));
  result.dragTraffic = result.requests.slice(beforeHover).filter(item=>item.name==="initiator");
  expect(result.dragTraffic).toEqual([]);
  await expect(file("target/row-002.txt")).toHaveCount(0);
  await scroll.evaluate(node=>node.scrollTop=0);
  result.afterCancel = await scroll.evaluate(async node => {
    const positions = [];
    for (let n=0;n<10;n++) {
      await new Promise(resolve=>requestAnimationFrame(resolve));
      positions.push(node.scrollTop);
    }
    return positions;
  });
  expect(result.afterCancel.at(-1)).toBe(0);
  await expect(file("target/row-002.txt")).toHaveCount(0);
  phase("themes");
  await page.waitForFunction(() => performance.getEntriesByName("code/didHandleExtensionPoint/themes", "mark").length > 0);
  for (const [name, scheme] of [["Light Modern","light"],["Dark High Contrast","contrast"],["Dark Modern","dark"]]) {
    const selection = command("workbench.action.selectTheme");
    const picker = page.locator(".quick-input-widget");
    await picker.locator("input").fill(name);
    await picker.locator(".quick-input-list .monaco-list-row").filter({hasText:name}).first().click();
    await selection;
    await page.mouse.move(0,0);
    await session(b).press("Shift+F10");
    await menu("标记已读").waitFor();
    await page.screenshot({path:artifact(scheme+".png")});
    if (scheme !== "contrast") {
      const check = Bun.spawn(["timeout","40","bash","-c",'ulimit -d 4194304; exec "$@"',"bash","bun","run","check:theme-contrast",
        "--",page.url(),"--cdp","http://127.0.0.1:"+fixture.cdp_port,"--selector",".monaco-workbench"],
        {stdout:"pipe",stderr:"pipe"});
      const [out,err,exit] = await Promise.all([new Response(check.stdout).text(),new Response(check.stderr).text(),check.exited]);
      await writeFile(artifact(scheme+".log"),out+err);
      expect(exit,err).toBe(0);
    }
    await page.keyboard.press("Escape");
  }
  phase("archive");
  await session(b).click({button:"right"});
  await menu("归档所选会话").click();
  await expect(page.getByRole("dialog")).toContainText("3/3",{timeout:18000});
  await page.getByRole("dialog").getByRole("button",{name:"关闭",exact:true}).last().click();
  await expect(session(a,observer)).toHaveCount(0);
  await command("backyard.archivedSessions.focus");
  const archived = page.locator(".archive-session-list");
  for (const title of ["A","B","C"]) await archived.getByRole("checkbox",{name:"选择 00 Tree "+title}).check();
  await archived.getByText("恢复所选会话 (3)").click();
  await expect.poll(() => order(observer),{timeout:18000}).toHaveLength(5);
  await observer.context().close();
  phase("open-file");
  const visible = file("row-004.txt",left);
  await visible.scrollIntoViewIfNeeded();
  const startFile = performance.now();
  await visible.click();
  const editor = page.locator('.monaco-editor[data-uri^="backyard-file:"]:visible').filter({hasText:"tree-fixture-4"});
  await editor.waitFor({state:"visible"});
  result.fileMs = performance.now()-startFile;
  result.fileOwner = await editor.getAttribute("data-uri");
  phase("budget");
  const token = await page.evaluate(async () => (await (await fetch("/api/gateway/auth/local-credential")).json()).data.token);
  const api = async (path,headers,options={}) => {
    const start = performance.now();
    const response = await page.context().request.fetch(new URL(path,base).href,{headers,...options});
    const buffer = await response.body();
    const value = JSON.parse(buffer);
    const timing = {path,ms:performance.now()-start,bytes:buffer.length,requestId:value.request_id};
    expect(response.ok(),JSON.stringify(value).slice(0,450)).toBe(true);
    expect(value.request_id).toBeTruthy();
    expect(value.request_id).toBe(response.headers()["x-request-id"]);
    return {timing, data:value.data};
  };
  const headers = {"X-Local-Token":token};
  const owner = (await api("/api/gateway/workspaces",headers)).data.active_workspace;
  const target = {...headers,"X-Backyard-Workspace-Id":owner.workspace_id,"X-Backyard-Target-Gateway-Id":owner.gateway_id};
  const snapshot = (await api("/api/v1/session-catalog/snapshot",target)).data;
  for (let offset=0;offset<110;offset+=10) await api("/api/v1/session-catalog/operations:enqueue",target,{method:"POST",data:{
    intents:Array.from({length:10},(_,index)=>({kind:"create_folder",name:"ZZ "+(1000+offset+index),
      client_operation_id:"op_"+crypto.randomUUID().replaceAll("-",""),client_sequence:offset+index+1,
      base_catalog_revision:snapshot.catalog_revision}))}});
  const children = "/api/v1/session-catalog/children?limit=100";
  await expect.poll(async ()=>(await api(children,target)).data.total,{timeout:30000}).toBe(115);
  await page.locator(".session-resource-row").filter({hasText:"ZZ 1000"}).first().waitFor();
  const measurements = result.samples = [];
  for (let round=0;round<=20;round++) {
    const started = performance.now();
    const workspaces = await api("/api/gateway/workspaces",headers);
    const current = await api("/api/v1/workspace",target);
    const directory = await api(children,target);
    expect(workspaces.data.active_workspace.workspace_id).toBe(owner.workspace_id);
    expect(current.data.workspace_id).toBe(owner.workspace_id);
    expect(directory.data.items).toHaveLength(100);
    expect(directory.data.cursor).toBeTruthy();
    await expect(page.locator(".session-resource-row").filter({hasText:"ZZ 1000"}).first()).toBeVisible();
    measurements.push({reads:[workspaces.timing,current.timing,directory.timing],ms:performance.now()-started});
  }
  const distribution = samples => {
    const sorted = samples.slice(1).sort((a,b)=>a-b);
    return {first:samples[0],p50:sorted[9],p95:sorted[18],max:sorted[19]};
  };
  result.navigation = distribution(measurements.map(row=>row.ms));
  result.business = [0,1,2].map(index=>distribution(measurements.map(row=>row.reads[index].ms)));
  result.dom = {sessions:await page.locator("[data-selection-key^='catalog:']").count(),
    files:await left.locator("[data-file-uri]").count(), totalFiles:540, totalCatalog:115};
  expect(result.navigation.p95).toBeLessThanOrEqual(1000);
  expect(result.navigation.max).toBeLessThanOrEqual(2000);
  expect(Math.max(result.fileMs,result.composerMs)).toBeLessThanOrEqual(2000);
  for (const item of result.business) {
    expect(item.first).toBeLessThanOrEqual(3000);
    expect(item.p95).toBeLessThanOrEqual(500);
    expect(item.max).toBeLessThanOrEqual(1500);
  }
  phase("dirty-editor");
  await editor.locator(".view-lines").click();
  await page.keyboard.press("End");
  await page.keyboard.type("-draft");
  await expect(editor).toContainText("tree-fixture-4-draft");
  await visible.press("Control+z");
  await expect(editor).toContainText("tree-fixture-4-draft");
  await editor.locator(".view-lines").click();
  await page.keyboard.press("Control+z");
  await expect(editor).not.toContainText("-draft");
  phase("file-actions");
  const leftRow = n => file("row-00"+n+".txt",left);
  await leftRow(4).press("F2");
  const rename = left.locator(".tree-name-input input");
  await expect(rename).toHaveValue("row-004.txt");
  await rename.press("Control+a");
  await rename.dispatchEvent("keydown",{key:"Escape",isComposing:true,bubbles:true});
  await expect(rename).toBeFocused();
  await rename.fill("row-005.txt");
  await rename.press("Enter");
  await expect(left.locator(".tree-name-input [role=alert]")).toContainText("已存在");
  await expect(rename).toHaveValue("row-005.txt");
  await rename.press("Escape");
  await expect(rename).toHaveCount(0);
  await expect(leftRow(4)).toBeFocused();
  await leftRow(4).click({modifiers:["Control"]});
  await leftRow(4).click({modifiers:["Control"]});
  await leftRow(5).click({modifiers:["Shift"]});
  await leftRow(4).click({button:"right"});
  await menu("比较所选文件").click({delay:120});
  const diff = page.locator(".monaco-diff-editor:visible");
  await expect(diff.locator(".editor.original")).toContainText("tree-fixture-4");
  await expect(diff.locator(".editor.modified")).toContainText("tree-fixture-5");
  phase("compare-in-steps");
  await leftRow(4).press("Escape");
  await leftRow(5).click({button:"right"});
  const marked = page.waitForResponse(r=>r.url().includes("placements/preview"));
  await menu("选择以进行比较").click({delay:120});
  expect((await marked).ok()).toBe(true);
  await leftRow(4).click({button:"right"});
  await menu("与已选项比较").click({delay:120});
  await expect(diff.locator(".editor.original")).toContainText("tree-fixture-5");
  await expect(diff.locator(".editor.modified")).toContainText("tree-fixture-4");
  phase("folder-search");
  const folder = file("target",left);
  await folder.click({button:"right"});
  await menu("在文件夹中查找").click({delay:120});
  const search = page.locator(".search-editor:visible");
  const input = search.getByRole("textbox",{name:/键入搜索词/});
  await expect(input).toBeEditable();
  await input.fill("tree-fixture-0");
  await input.press("Enter");
  await expect(search.locator(".monaco-editor .view-lines")).toContainText("tree-fixture-0",{timeout:15000});
  await expect(search).toContainText("00-tree/target");
  phase("folder-terminal");
  await folder.click({button:"right"});
  const create = page.waitForResponse(r=>r.request().method()==="POST" && r.url().endsWith("/resources/terminals"),{timeout:20000});
  await menu("在此目录打开终端").click({delay:120});
  const terminal = await create;
  const body = await terminal.json();
  result.terminal = {status:terminal.status(), requestId:body.request_id, path:terminal.request().postDataJSON().cwd_relative,
    workspace:body.data?.workspace_id};
  expect(result.terminal.path).toBe(await folder.getAttribute("data-file-uri"));
  if (fixture.terminal) {
    expect(terminal.ok(),JSON.stringify(body).slice(0,450)).toBe(true);
    expect(result.terminal.workspace).toBe(owner.workspace_id);
    expect(body.data.metadata.cwd_relative).toBe("00-tree/target");
  } else {
    expect(terminal.status()).toBe(503);
    expect(body.detail).toContain("Terminal 插件");
  }
  phase("complete");
} catch (cause) {
  result.failure = String(cause);
  if (page) {
    await page.screenshot({path:artifact("failure.png")});
    result.dom = (await page.locator(".session-resource-row, .session-resource-issue, .files-tree-root").allTextContents()).join("|").slice(0,2000);
  }
  throw cause;
} finally {
  await writeFile(output,JSON.stringify(result,null,2));
  await browser?.close();
  await release();
}
