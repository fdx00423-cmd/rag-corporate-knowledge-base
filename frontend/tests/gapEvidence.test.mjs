import test from 'node:test'
import assert from 'node:assert/strict'
import {suggestEvidence} from '../src/gapEvidence.ts'

const gap={status:'pending',domain:'数据备份',topic:'数据备份通用问题',owner_department:'运维部',
  document_refs:[],submitted_by:null,revalidation_result:null,auto_review:null}
const doc={id:'public',filename:'数据备份与恢复演练手册.md',kb_id:'kb',department:null}
const options={can_supplement:true,knowledge_bases:[{id:'kb',requires_public:true}],documents:[doc]}

test('only a single title hit within each eligible scope is offered',()=>{
  const departmentDoc={...doc,id:'local',department:'运维部'}
  const other={...doc,id:'other',kb_id:'second'}
  const all={...options,documents:[doc,departmentDoc,other]}
  assert.deepEqual(suggestEvidence(gap,all),['public'])
  assert.deepEqual(suggestEvidence(gap,{...all,knowledge_bases:[...options.knowledge_bases,
    {id:'second',requires_public:true}]}),['public','other'])
  assert.deepEqual(suggestEvidence(gap,{...all,knowledge_bases:[{id:'kb',requires_public:false}]}),[])
  assert.deepEqual(suggestEvidence(gap,{...options,documents:[departmentDoc]}),[])
  assert.deepEqual(suggestEvidence({...gap,topic:'备份保留周期'},options),[])
})

test('never replace a review, existing answer, previous evidence or inaccessible material',()=>{
  for(const change of [{auto_review:{}},{document_refs:[doc]},{submitted_by:'user'},{status:'in_review'},
    {status:'resolved'},{revalidation_result:'failed'}]){
    assert.deepEqual(suggestEvidence({...gap,...change},options),[])
  }
  assert.deepEqual(suggestEvidence(gap,{...options,can_supplement:false}),[])
  assert.deepEqual(suggestEvidence(gap,{...options,questions:[{document_id:'answer'}]}),[])
  assert.deepEqual(suggestEvidence(gap,{...options,knowledge_bases:[...options.knowledge_bases,
    {id:'empty',requires_public:true}]}),[])
})
