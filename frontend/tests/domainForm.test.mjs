import test from 'node:test'
import assert from 'node:assert/strict'
import { readFileSync } from 'node:fs'
import {binding,canAdd,fieldSpec,leaf,options,parts} from '../src/domainForm.ts'

test('model form resolves an attribute through a named chain or direct references', () => {
  const model=JSON.parse(readFileSync(new URL('../src/domain-example.json',import.meta.url),'utf8'))
  const {inputs}=model.decisions.采购风险复核
  const direct=fieldSpec(model,inputs,'供应商.所属公司.母集团.风险等级')
  assert.equal(fieldSpec(model,inputs,'供应商.所属集团.风险等级'),direct)
  assert.deepEqual(options(model,direct),['低','中','高','极高'])
  assert.deepEqual(options(model,inputs.供应商),['海棠工业'])
  assert.equal(fieldSpec(model,inputs,'供应商.未知属性'),undefined)
  assert.equal(fieldSpec(model,inputs,'申请金额.所属集团'),undefined)
})

test('new conditions keep boolean types and draft bindings exclude display fields', () => {
  assert.deepEqual(leaf({有发票:{kind:'boolean'}}),{field:'有发票',op:'eq',value:true})
  const pin={document_id:'d',version:2,chunk_id:'c',digest:'x'}
  assert.deepEqual(binding({...pin,filename:'file',quote:'quote',location:'loc'}),pin)
  assert.equal(canAdd('已有',{已有:{}}),false)
  assert.equal(canAdd('__proto__',{}),false)
  assert.deepEqual(parts('A, B，C、D '),['A','B','C','D'])
})
