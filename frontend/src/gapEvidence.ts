type Gap = {
  topic:string; domain:string; status:string; owner_department:string|null
  document_refs:unknown[]; auto_review:unknown; revalidation_result:unknown; submitted_by:string|null
}
type Options = {
  can_supplement?:boolean
  knowledge_bases:{id:string;requires_public:boolean}[]
  documents:{id:string;kb_id:string;filename:string;department:string|null}[]
  questions?:{document_id:string|null}[]
}

// Only suggest from the server's SQL-filtered list. Filename matches are never proof.
export function suggestEvidence(gap:Gap, options:Options):string[] {
  if(!options.can_supplement || !['pending','in_progress'].includes(gap.status) ||
     gap.auto_review || gap.revalidation_result || gap.document_refs.length || gap.submitted_by ||
     options.questions?.some(q=>q.document_id) || options.knowledge_bases.length>100) return []
  const subject=gap.topic===gap.domain+'通用问题'?gap.domain:gap.topic
  if(!subject || subject==='待分类' || subject.length<2) return []
  const ids:string[]=[]
  for(const kb of options.knowledge_bases){
    const hits=options.documents.filter(d=>d.kb_id===kb.id &&
      (d.department===null || (!kb.requires_public && d.department===gap.owner_department)) &&
      d.filename.replace(/\.[^.]+$/,'').includes(subject))
    if(hits.length!==1) return []
    ids.push(hits[0].id)
  }
  return ids
}
