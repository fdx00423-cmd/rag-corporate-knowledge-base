export type Binding={document_id:string;chunk_id:string;version:number;digest:string}
export type Source=Binding & {filename:string;location:string;quote:string}
export type Repair={revision:number; repairs:{subject:string; old_version:number; source:Source}[]}
export type Alignment={incoming:string; existing:string; fields:string[]; filename?:string}
export type Review={definition:Model; notes:string[]; sources:Source[]; skipped:number; narrow:boolean
  alignments?:Alignment[]; contributions?:{filename:string;objects:string[];decisions:string[]}[]}
export type Value=string|boolean
export type Spec={kind:string;unit?:string;to?:string;required?:boolean;choices?:string[];aliases?:string[]}
export type Fields=Record<string,Spec>
export type Node={all?:Node[];any?:Node[];not?:Node;field?:string;op?:string;value?:Value|Value[];other?:string}
export type Rule={name:string;priority:number;effect:'review'|'exempt';when:Node}
export type Table={department:string;source:Partial<Binding>;inputs:Fields;applies?:Node;rules:Rule[]}
export type Model={
  types?:Record<string,Fields>
  objects?:Record<string,{type:string;aliases?:string[];values?:Record<string,Value>}>
  paths?:Record<string,{start:string;steps:string[];aliases?:string[]}>
  decisions?:Record<string,Table>
}
export function binding({document_id,chunk_id,version,digest}:Source):Binding {
  return {document_id,chunk_id,version,digest}
}
export const kinds:Record<string,string>={number:'数值',integer:'整数',text:'文本',boolean:'是 / 否',date:'日期',ref:'对象引用'}
export const numeric=(kind:string)=>kind==='integer'||kind==='number'
export const parts=(text:string)=>text.split(/[,，、]/).map(s=>s.trim()).filter(Boolean)
export const canAdd=(name:string, group?:object)=>!!name && !(name in (group??{}))
export function fieldSpec(model:Model, fields:Fields, field:string):Spec|undefined {
  const [head,...tail]=field.split('.')
  let spec:Spec|undefined=fields[head]
  for(const part of tail) {
    if (!spec?.to) return
    const chain=model.paths?.[part]
    const steps:string[]=chain?.start===spec.to ? chain.steps : [part]
    for(const step of steps) spec=spec?.to ? model.types?.[spec.to]?.[step] : undefined
  }
  return spec
}
export function leaf(fields:Fields, field=Object.keys(fields)[0]??''):Node {
  return {field,op:'eq',value:fields[field]?.kind==='boolean'?true:''}
}
export function options(model:Model, spec:Spec) {
  return spec.kind==='ref' ? Object.keys(model.objects??{}).filter(k=>model.objects?.[k].type===spec.to) : spec.choices
}
