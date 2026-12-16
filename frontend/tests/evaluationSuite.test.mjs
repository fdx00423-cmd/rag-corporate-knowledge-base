import test from 'node:test'
import assert from 'node:assert/strict'
import { entry, cases, parseSuite } from '../src/evaluationSuite.ts'

const suite={name:'采购测试',view:'employee',department:'采购部',cases:[
  {id:'关系',text:'上级集团 海棠厂',expected:{status:'answered',answers:['云湾集团'],documents:[]}},
  {id:'多值',text:'采购申请需要什么',expected:{status:'answered',answers:['甲','乙'],documents:['采购.md','材料.md']}},
  {id:'待标注',text:'差旅住宿费650元超标吗？'}
]}
test('题集与报告导入保留视角、多值、无引用预期和未标注题',()=>{
  for(const file of [suite,{suite, results:[]}]){
    const data=parseSuite(JSON.stringify(file))
    assert.deepEqual(data,suite)
    assert.deepEqual(cases(data.cases.map(entry)),suite.cases)
  }
})

test('保留精确数值字符串和布尔值，拒绝非法输入或重复题号',()=>{
  const one={id:'A',text:'采购复核',inputs:{金额:'50000.0001',豁免:false},expected:{status:'review'}}
  assert.deepEqual(cases([entry(one)]),[one])
  assert.throws(()=>cases([entry(one),entry(one)]),/重复/)
  assert.throws(()=>cases([entry({...one,inputs:{金额:50000}})]),/字符串/)
  assert.throws(()=>cases([entry({...one,expected:{status:'answered'}})]),/答案/)
})

test('不静默丢弃导入的预期条件或部门范围',()=>{
  for(const expected of [{status:'unknown',answers:['甲']},{status:'unknown',documents:'甲.md'},{status:'invalid'},
    {status:'answered',answers:['甲'],evidence:['乙']}]){
    assert.throws(()=>parseSuite(JSON.stringify({...suite,cases:[{id:'X',text:'测试',expected}]})))
  }
  assert.throws(()=>parseSuite(JSON.stringify({...suite,view:'admin'})),/视角/)
})
