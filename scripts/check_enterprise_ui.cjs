// Built Vue application with isolated FastAPI routes and a local in-memory login.
const path = require('node:path')
const assert = require('node:assert/strict')
const root = path.resolve(__dirname,'..')
const { chromium } = require(path.join(root,'work/esp32-browser-check/node_modules/playwright-core'))
const origin = 'http://127.0.0.1:61767'
const bridge = require('node:child_process').spawn(path.join(root,'.venv/Scripts/python.exe'),
  ['-B',path.join(__dirname,'enterprise_ui_fixture.py')],{cwd:root,env:{...process.env,PYTHONUTF8:'1'},stdio:['pipe','pipe','inherit']})
const queue=[]
require('node:readline').createInterface({input:bridge.stdout}).on('line',s=>queue.shift()(JSON.parse(s)))
const ready=new Promise(resolve=>queue.push(resolve))
function send(request){
  return new Promise(resolve=>{
    queue.push(resolve)
    bridge.stdin.write(JSON.stringify(request)+'\n')
  })
}
const errors=[]
async function run(){
  const {kb}=await ready
  const browser=await chromium.launch({channel:'msedge',headless:true})
  try{
    for(const [width,role] of [[1440,'admin'],[390,'user']]){
      const page=await browser.newPage({viewport:{width,height:960},locale:'zh-CN'})
      let filings=0, latestInputs, applicationId
      page.setDefaultTimeout(12000)
      page.on('pageerror',e=>errors.push(String(e)))
      await page.addInitScript(()=>sessionStorage.setItem('kb-token','localtest'))
      await page.route('**/*',async route=>{
        const req=route.request(),url=new URL(req.url())
        if(url.origin!==origin)return route.abort()
        if(url.pathname.startsWith('/api/ontology/') || url.pathname.startsWith('/api/admin/knowledge-gaps')){
          if(url.pathname.endsWith('/requests')) filings++
          if(url.pathname.endsWith('/trial')) latestInputs=req.postDataJSON().inputs
          const response=await send({role,path:url.pathname+url.search,data:JSON.parse(req.postData()||'null'),method:req.method()})
          if(url.pathname.endsWith('/requests'))applicationId=response.json.id
          if(response.status>=400)errors.push(response)
          return route.fulfill(response)
        }
        const api={
          '/api/auth/department-session':{token:'localtest',user:{id:1,role,username:'本地演示',department:role==='admin'?null:'采购部',feedback_enabled:true,gaps_enabled:true}},
          '/api/kbs':[{id:kb,name:'企业制度与IT支持',visibility:'public',department:null,deleting:0,description:''}],
          '/api/admin/overview':{},
          '/api/environment/notifications/unread':{count:0}
        }
        if(url.pathname.startsWith('/api/'))return route.fulfill({json:api[url.pathname]??[]})
        return route.fulfill({path:path.join(root,'frontend/dist',url.pathname.startsWith('/assets/')?url.pathname:'index.html')})
      })
      await page.goto(origin+'/')
      await page.getByRole('button',{name:'全业务流程',exact:true}).click()
      const box=page.locator('.catalog')
      await box.getByText((role==='admin'?'67':'18')+' 项可见业务',{exact:false}).waitFor()
      await box.getByLabel('适用部门').selectOption('采购部')
      assert.equal(await box.locator('nav button').count(),7)
      await box.locator('nav button').filter({hasText:'收货验收凭证'}).click()
      await box.locator('.steps button').last().click()
      await box.locator('form select').first().selectOption({label:'否'})
      await box.getByText('需部门复核',{exact:true}).waitFor()
      assert.equal(filings,0)
      const widths=await box.evaluate(e=>[e.scrollWidth,e.clientWidth,document.body.scrollWidth])
      console.log(width,widths)
      assert(widths[0]<=widths[1]+1 && widths[2]<=width+1)
      await box.screenshot({path:path.join(root,'work','auto-process-'+width+'.png')})
      if(role==='user'){
        const note=box.getByLabel('申请说明')
        assert.match(await note.inputValue(),/对账交接.*未满足/)
        await note.fill('仅在临时副本验证对账交接')
        await box.locator('form select').first().selectOption({label:'是'})
        await box.getByText('本项未发现偏差',{exact:false}).waitFor()
        assert.equal(await note.inputValue(),'仅在临时副本验证对账交接')
        await box.getByText('恢复自动说明').click()
        assert.doesNotMatch(await note.inputValue(),/未满足/)
        await box.locator('form select').first().selectOption({label:'否'})
        await box.getByText('需部门复核',{exact:true}).waitFor()
        assert.match(await note.inputValue(),/未满足/)
        await box.getByText('确认提交业务申请',{exact:true}).click()
        await box.getByText('已提交 · 部门审批',{exact:false}).waitFor()
        await box.locator('summary').filter({hasText:'近期关联申请'}).click()
        await box.getByText('对账交接 · 部门审批',{exact:false}).waitFor()
        const change=await send({role:'department_manager',path:'/api/organization/requests/'+applicationId,
          method:'PATCH',data:{action:'approve',revision:1,note:'隔离演练审批'}})
        assert.equal(change.status,200)
        await page.evaluate(()=>window.dispatchEvent(new Event('online')))
        await box.getByText('已提交 · 待执行',{exact:false}).waitFor()
        await box.locator('.steps button').first().click()
        await box.locator('.steps button').last().click()
        await box.getByText('已提交 · 待执行',{exact:false}).waitFor()
        assert.equal(filings,1)
        await box.getByText('另办一笔').click()
        assert.equal(await box.locator('.outcome').count(),0)
      }
      await box.locator('nav button').filter({hasText:'采购需求受理'}).click()
      await box.locator('.steps button').nth(1).click()
      const trigger=box.getByLabel('涉及验收指标变更')
      const extra=box.getByLabel('已同步相关验收人')
      assert.equal(await extra.count(),0)
      await box.getByLabel('已核实规格疑义并同步验收指标变化').selectOption({label:'是'})
      await trigger.selectOption({label:'是'})
      await box.getByText('待补充 · 已同步相关验收人').waitFor()
      await extra.selectOption({label:'否'})
      await box.getByText('命中 · 需同步验收人').waitFor()
      await trigger.selectOption({label:'否'})
      assert.equal(await extra.count(),0)
      await box.getByText('本项未发现偏差',{exact:false}).waitFor()
      assert(!('已同步相关验收人' in latestInputs))
      await trigger.selectOption({label:'是'})
      await box.getByText('待补充 · 已同步相关验收人').waitFor()
      await box.getByLabel('适用部门').selectOption('全员')
      await box.getByLabel('检索流程与主题').fill('报价比选')
      await box.locator('nav button').filter({hasText:'采购与供应商'}).click()
      await box.locator('.steps button[aria-pressed=true]').filter({hasText:'报价比选'}).waitFor()
      await box.getByLabel('已核实常规比选或独家来源审批依据').selectOption({label:'是'})
      await box.locator('form label').filter({has:page.getByText('独家来源',{exact:true})}).locator('select').selectOption({label:'否'})
      await box.getByLabel('预计采购金额').fill('20000')
      await box.getByLabel('有效报价').fill('2')
      await box.getByText('命中 · 核实常规报价数量').waitFor()
      await box.getByLabel('有效报价').fill('3')
      assert.equal(await box.getByText('确认提交业务申请',{exact:true}).count(),0)
      await box.getByText('本项未发现偏差',{exact:false}).waitFor()
      assert.equal(filings,role==='user'?1:0)
      console.log(width,'automatic trial, conditional inputs, routing and draft protection OK')
      if(role==='admin'){
        await page.goto(origin+'/admin')
        const loaded=page.waitForResponse(r=>new URL(r.url()).pathname==='/api/admin/knowledge-gaps')
        await page.locator('.pane-tabs').getByRole('button',{name:'知识缺口',exact:true}).click()
        const pageData=await (await loaded).json()
        await page.locator(pageData.total?'.gap-results':'.gap-empty').first().waitFor()
        const row=page.locator('.gap-results tbody tr').filter({hasText:'数据备份通用问题'}).filter({hasText:'待补充'})
        if(pageData.items.some(i=>i.topic==='数据备份通用问题' && i.status==='pending' && !i.document_refs.length
            && !i.revalidation_result && !i.auto_review) && await row.count()===1){
          await row.getByText('详情').click()
          const dialog=page.getByRole('dialog',{name:'知识缺口详情'})
          await dialog.getByText('已按标题自动选入',{exact:false}).waitFor()
          await dialog.getByText(/数据备份与恢复演练手册/).first().waitFor()
          assert(await dialog.getByRole('button',{name:'提交并自动复验'}).isEnabled())
          await dialog.screenshot({path:path.join(root,'work','auto-gap.png')})
          console.log('Existing public backup manual suggested for the pending gap (read-only)')
        }
      }
      await page.close()
    }
    assert.deepEqual(errors,[])
    console.log('PASS')
  }finally{await browser.close()}
}
run().catch(e=>{console.error(e,errors);process.exitCode=1}).finally(()=>bridge.stdin.end())
