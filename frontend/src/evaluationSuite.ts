export const statuses:Record<string,string> = {
  answered:'关系答案',review:'需复核',exempt:'豁免',outside:'不适用',unknown:'信息不足',unmatched:'未命中',
  breach:'超出限值',within:'符合限值',conflict:'冲突',ambiguous:'路径歧义',absent:'无依据',incomplete:'路径不完整',inactive:'依据不适用'
}
type Expectation = {status:string; answers?:string[]; documents?:string[]}
export type Case = {id:string; text:string; inputs?:Record<string,string|boolean>; expected?:Expectation}
export type Suite = {name:string; cases:Case[]; view?:'employee'|'admin'; department?:string|null}
export type Entry = {id:string; text:string; inputs:string; status:string; answers:string; documents:string; noDocuments:boolean}
export function entry(item:Case):Entry {
  return {id:item.id, text:item.text, inputs:item.inputs?JSON.stringify(item.inputs):'',
    status:item.expected?.status ?? '', answers:(item.expected?.answers ?? []).join('\n'),
    documents:item.expected?.documents?.join('\n') ?? '', noDocuments:item.expected?.documents?.length===0}
}
const split=(s:string)=>s.split('\n').map(v=>v.trim()).filter(Boolean)
export function cases(rows:Entry[]):Case[] {
  const seen=new Set<string>()
  return rows.map(row=>{
    const id=row.id.trim(), text=row.text.trim()
    if(!id || !text || seen.has(id))throw Error('请填写题号和问题，题号不能重复。')
    if(id.length>64 || text.length>512)throw Error('题号最多 64 字，问题最多 512 字。')
    seen.add(id)
    const item:Case={id,text}
    if(row.inputs.trim()){
      try {item.inputs=JSON.parse(row.inputs)}
      catch {throw Error(id+' 的输入字段不是有效 JSON。')}
      if(!item.inputs || typeof item.inputs!=='object' || Array.isArray(item.inputs)
        || Object.values(item.inputs).some(v=>typeof v!=='string' && typeof v!=='boolean'))
        throw Error(id+' 的输入须为对象，数值请使用十进制字符串。')
    }
    if(row.status){
      if(!Object.hasOwn(statuses,row.status))throw Error(id+' 的预期状态无效。')
      item.expected={status:row.status}
      if(row.status==='answered'){
        item.expected.answers=split(row.answers)
        if(!item.expected.answers.length)throw Error(id+' 请填写预期的关系答案。')
      }
      if(row.noDocuments)item.expected.documents=[]
      else if(row.documents.trim())item.expected.documents=split(row.documents)
      for(const list of [item.expected.answers,item.expected.documents]){
        if(list?.some(v=>v.length>256))throw Error(id+' 的单个答案或文件名超过 256 字。')
      }
      if((item.expected.answers?.length ?? 0)>16 || (item.expected.documents?.length ?? 0)>8)
        throw Error(id+' 最多填写 16 个答案和 8 个文件名。')
    }
    return item
  })
}

export function parseSuite(text:string):Suite {
  const raw=JSON.parse(text)
  const suite=raw?.suite ?? raw
  if(!suite || typeof suite.name!=='string' || !suite.name.trim() || suite.name.length>80 || !Array.isArray(suite.cases) ||
    !suite.cases.length || suite.cases.length>30 || !['admin','employee'].includes(suite.view ?? 'admin') ||
    (suite.department!=null && typeof suite.department!=='string'))throw Error('请选择包含名称和 1 至 30 题的评测 JSON 文件。')
  if(suite.view!=='employee' && suite.department!=null)throw Error('带部门的题集请指定员工视角。')
  const validList=(list:unknown)=>Array.isArray(list) && list.every(v=>typeof v==='string' && v.trim() && !v.includes('\n'))
  for(const item of suite.cases){
    if(!item || typeof item.id!=='string' || typeof item.text!=='string' ||
      Object.keys(item).some(k=>!['id','text','inputs','expected'].includes(k)))throw Error('请核对题号、问题和输入字段格式。')
    const ex=item.expected
    if(ex!=null && (!Object.hasOwn(statuses,ex.status) || Object.keys(ex).some(k=>!['status','answers','documents'].includes(k))
      || (ex.answers!==undefined && (!validList(ex.answers) || (ex.status!=='answered' && ex.answers.length)))
      || (ex.documents!=null && !validList(ex.documents))))throw Error(item.id+' 的预期结论、答案或文件名格式错误。')
  }
  cases(suite.cases.map(entry))
  return suite
}
