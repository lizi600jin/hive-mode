// Run with Playwright installed. CHROME_BIN and SCREENSHOT_DIR are optional.
const {chromium}=require('playwright'), assert=require('node:assert/strict'), path=require('node:path');
const root=path.resolve(__dirname,'..'), out=process.env.SCREENSHOT_DIR;
const model='person-deepseek-v4-1-flash-261017';
function fixture(count,groups){
  const members={
    '@coordinator':{role:'coordinator',status:'coordinating',model:'person-kimi-k3-1-pro-261111'},
    '@verifier':{role:'verifier',status:'cross-verifying',model},
    '@monitor':{role:'monitor',status:'watching',model:'builtin'}
  },tasks={},lanes={};
  const titles=['逐笔实扣记录','模型倍率预留','校验并发预算','蜂巢拓扑布局','适配窄屏视图','交互回归测试','多线交叉核验','核验结果解析','中断状态恢复'];
  for(let i=0;i<count;i++){
    const id='T'+(i+1),n=Math.floor(i*groups/count)+1,worker='@worker-'+n,lane='L'+n;
    members[worker]??={role:'worker',model,status:n===2?'working':'done',task_id:id};
    tasks[id]={id,worker,title:titles[i%titles.length],model,status:['done','done','verifying','done','running','pending','done','failed','done'][i%9],est_cost:.02};
    (lanes[lane]??={name:'工作流 '+lane,tasks:[],cross_verify:groups>1}).tasks.push(id);
  }
  return {goal:'Hive Mode v2 · 逐笔实扣与多线交叉核验',tasks,members,lanes,status:'running',max_workers:3,
    total_calls:18,est_cost:.0588,credits_used:.0588,free_quota_total:.05,budget_cap:.2,cross_verify:groups>1};
}
(async()=>{
 const browser=await chromium.launch({executablePath:process.env.CHROME_BIN||undefined});
 try{
  const page=await browser.newPage({viewport:{width:1600,height:1000}}),errors=[];
  page.on('pageerror',err=>{console.error(err);errors.push(err.message)});page.setDefaultTimeout(4000);
  page.on('dialog',d=>d.accept());
  let st=fixture(9,3),generation=0;
  async function showFixture(next){
    st={...next,updated_at:'fixture-'+(++generation)};
    await page.evaluate(()=>poll());
    // An interval poll may already be in flight. Wait for this exact fixture to render.
    await page.waitForFunction(version=>S.state.updated_at===version,st.updated_at);
    await page.evaluate(async()=>{await document.fonts.ready;await new Promise(requestAnimationFrame)});
  }
  await page.route('**/*',r=>{
    const url=new URL(r.request().url()).pathname;
    if(url==='/dashboard.html'||/^\/assets\/avatars\/\w+\.png$/.test(url))return r.fulfill({path:path.join(root,url)});
    if(url==='/board.jsonl')return r.fulfill({body:''});
    const current={worker_model:model,verifier_model:model,final_verifier_model:model,preset:'balanced',max_workers:3};
    return r.fulfill({json:url==='/state.json'?st:url==='/api/config'?{current,catalog:[{id:model,efforts:['high']}]}:{control:{},ready:[]}});
  });
  await page.goto('http://127.0.0.1/dashboard.html');
  await page.waitForSelector('.hive-cell');
  for(const container of ['#fleetList','#centerView']){
    await page.waitForFunction(selector=>{
      const img=document.querySelector(selector+' [data-worker="@coordinator"] img');
      return img?.src.endsWith('/assets/avatars/kimi.png')&&img.naturalWidth>0;
    },container);
  }
  assert.equal(await page.textContent('#budgetVal'),'待核对');
  for(const width of [1600,1280,1024,390]){
    await page.setViewportSize({width,height:width===390?844:1000});
    for(const [count,groups] of [[9,3],[12,1],[12,3],[12,4],[12,2]]){
      await showFixture(fixture(count,groups));
      const result=await page.evaluate(()=>{
        const box=document.querySelector('#centerView');
        const cells=[...box.querySelectorAll('.hive-cell')].map(e=>e.getBoundingClientRect());
        const overlap=cells.some((a,i)=>cells.slice(i+1).some(b=>Math.hypot(a.x-b.x,a.y-b.y)<a.width-1));
        const clipped=[...box.querySelectorAll('.pill,.hc-credit')].filter(e=>e.scrollWidth>e.clientWidth+1).map(e=>e.textContent);
        return {count:cells.length,overlap,clipped,overflow:Math.max(0,box.scrollWidth-box.clientWidth,document.body.scrollWidth-innerWidth),
          links:box.querySelectorAll('.lane-link.cross').length};
      });
      if(out&&((count===9&&groups===3)||groups===1))await page.screenshot({path:path.join(out,'hive-'+width+'-'+groups+'.png')});
      assert.deepEqual(result,{count:count+3,overlap:false,clipped:[],overflow:0,links:groups===1?0:groups===2?1:groups},width+'px '+groups+' lanes '+JSON.stringify(result));
    }
    await page.click('#cfgBtn');
    for(const id of ['cLightSteps','cCrossVerify','cCrossAck','cGlobal']){
      await page.locator('label:has(> #'+id+')').click();
      assert.ok(await page.isChecked('#'+id));
    }
    await page.click('#cfgClose');
    console.log(width+'px OK');
  }
  st=fixture(9,3);
  st.status='completed';
  st.total_calls=1;
  st.billed_calls=0;
  st.billing_entries=[{id:'entry1',task_id:'T1',phase:'执行',time:'2026-12-19T12:15:32',model,charged:null}];
  await page.route('**/api/billing',async route=>{
    const body=route.request().postDataJSON();
    assert.equal(body.id,'entry1');
    assert.equal(body.previous,st.billing_entries[0].charged);
    st.billing_entries[0].charged=body.charged;
    st.billed_calls=Number(body.charged!==null);
    st.credits_used=body.charged??0;
    await route.fulfill({json:{ok:true}});
  });
  st.light_steps=true;
  st.tasks.T1.steps=['第一步','第二步'];
  st.tasks.T1.step_reports=['ok'];
  await showFixture(st);
  assert.match(await page.textContent('#taskProg'),/轻量分步/);
  assert.ok(await page.isDisabled('#mergeBtn'));
  await page.click('#billBtn');
  await page.click('.bill-entry button[type=button]');
  await page.waitForFunction(()=>document.querySelector('#budgetVal').textContent==='0.0000 积分');
  await page.fill('.bill-entry input','15.73');
  await page.click('.bill-entry button.primary');
  await page.waitForFunction(()=>document.querySelector('#budgetVal').textContent==='15.7300 积分');
  await page.fill('.bill-entry input','');
  await page.click('.bill-entry button.primary');
  await page.waitForFunction(()=>document.querySelector('#budgetVal').textContent==='待核对');
  assert.deepEqual(errors,[]);
 }finally{await browser.close()}
})().catch(e=>{console.error(e);process.exitCode=1});
