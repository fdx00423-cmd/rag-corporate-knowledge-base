"""Narrow, source-bound context for explicitly named complete-workflow requests.

Titles locate documents. Only source-validated body quotes support requested
facets; this module does not change retrieval distances or confidence weights.
"""
from dataclasses import dataclass
from pathlib import PurePath
import os
import re
import unicodedata

import sources


@dataclass(frozen=True)
class Request:
    title: str
    facets: tuple[str, ...]

    def slots(self):
        names={'process':'办理步骤','review':'复核要求','records':'记录要求','archive':'归档要求'}
        return [f'《{self.title}》的{names[facet]}是什么？' for facet in self.facets]


def normalize_title(value):
    return ''.join(unicodedata.normalize('NFKC',value).split()).casefold()


def parse_request(question):
    if os.getenv('KB_WORKFLOW_CONTEXT_ENABLED','true').strip().lower() not in {'true','1'}:return None
    names=re.findall(r'《([^《》]+)》',question or '')
    if len(names)!=1:return None
    match=re.fullmatch(r'(?:请说明)?《([^《》]+)》(.*)',(question or '').strip())
    if not match:return None
    tail=match[2].strip().rstrip('？?。.!！')
    if re.fullmatch(r'的处理流程[、，,]核对事项(?:和|与|、)记录要求(?:是什么)?',tail):
        return Request(match[1],('process','review','records'))
    if re.fullmatch(r'中的具体办理步骤[、，,]复核要求(?:与|和|、)归档要求',tail):
        return Request(match[1],('process','review','archive'))
    return None


def parse_slot(slot):
    match=re.fullmatch(r'《([^《》]+)》的(办理步骤|复核要求|记录要求|归档要求)是什么？',slot)
    if not match:return None
    return match[1],{'办理步骤':'process','复核要求':'review','记录要求':'records','归档要求':'archive'}[match[2]]


def is_body(text,title):
    lines=[line.strip() for line in text.splitlines() if line.strip()]
    if not lines or sources.heading_only(text):return False
    if lines[0].startswith(('文档性质：','适用范围：','版本：')):return False
    label=re.sub(r'[（(](?:演示(?:资料|数据|版)?|测试资料)[）)]$','',text.strip().lstrip('#').strip())
    return normalize_title(label)!=normalize_title(title)


def supports_facet(facet,quote):
    # Explicit retention wording is required: operational records/status updates
    # alone do not establish archive requirements or resolve business boundaries.
    patterns={
      'process':r'提交|填写|发起|办理|开通|申请|审批|确认|登记|提供|核对|记录|整理|建立|列明|明确|梳理|发布|更新|提取|统计|执行|检查|核查|使用|通知|交付|录入|保留',
      'review':r'复核|核对|核查|审核|审查|检查|复查|复测|复验|检验|验收|比对|比较|验证|确认',
      'records':r'登记|记录|保留|保存|归档|台账|清单|回执|凭证|上传|工单|填写|备注',
      'archive':r'归档|存档|留存|保留|保存',
    }
    return bool(re.search(patterns[facet],quote))


def section_key(locator):
    if locator.get('kind')=='paragraph':return 'paragraph:'+str(locator['paragraph_no'])
    if locator.get('kind')=='page':return 'page:'+str(locator['page_no'])
    return 'cells:'+str(locator.get('sheet_name'))+':'+str(locator.get('cell_range'))


def bound(item):
    context=item.get('_workflow')
    if (not isinstance(context,dict) or context.get('origin')!='sql_source'
            or context.get('document_id')!=item.get('document_id')
            or context.get('version')!=item.get('version')
            or normalize_title(context.get('title',''))!=normalize_title(PurePath(item.get('filename','')).stem)):
        return None
    return context


def select(candidates,limit=8):
    if os.getenv('KB_WORKFLOW_CONTEXT_ENABLED','true').strip().lower() not in {'true','1'}:return None
    contexts=[bound(item) for item in candidates.values() if bound(item)]
    if not contexts:return None
    identities={(x['document_id'],x['version'],x['title']) for x in contexts}
    if len(identities)!=1:return None
    context=contexts[0]
    body=[]
    for item in candidates.values():
        meta=bound(item)
        if not meta or (meta['document_id'],meta['version'],meta['title']) not in identities:continue
        choices={n:choice for n,choice in item['choices'].items()
                 if is_body(choice['text'],meta['title']) and not sources.reference_only(choice['text'])}
        if len(choices)>1:
            choices={n:choice for n,choice in choices.items() if choice['text']!=item['excerpt']}
        if choices and is_body(item['excerpt'],meta['title']):body.append({**item,'choices':choices})
    body.sort(key=lambda item:(item['locator'].get('paragraph_no',item['locator'].get('page_no',0)),item['locator'].get('start',0)))
    # Prefer required facet evidence before filling neighbors, within the existing
    # eight-chunk model context. Whole-workflow coverage still needs all stages.
    reserved=[]
    for facet in context['facets']:
        item=next((item for item in body if supports_facet(facet,'\n'.join(c['text'] for c in item['choices'].values()))),None)
        if item and item['chunk_id'] not in {x['chunk_id'] for x in reserved}:reserved.append(item)
    selected=reserved+[item for item in body if item['chunk_id'] not in {x['chunk_id'] for x in reserved}]
    selected=selected[:limit]
    selected.sort(key=lambda item:(item['locator'].get('paragraph_no',item['locator'].get('page_no',0)),item['locator'].get('start',0)))
    return {n:{**item,'number':n} for n,item in enumerate(selected,1)}


def annotate_coverage(lookup,verified):
    seen={}
    for segment in verified:
        for identity in segment['chunk_ids']:
            item=lookup.get(identity);meta=bound(item) if item else None
            if (meta and is_body(segment['quote'],meta['title'])
                    and sources.quote_span(item['excerpt'],segment['quote']) is not None):
                key=(meta['document_id'],meta['version'],meta['source_generation'])
                seen.setdefault(key,set()).add(meta['section'])
    result={}
    for identity,item in lookup.items():
        meta=bound(item)
        if meta:
            key=(meta['document_id'],meta['version'],meta['source_generation'])
            complete=bool(meta['required_sections']) and set(meta['required_sections'])<=seen.get(key,set())
            result[identity]={**item,'_workflow_process_complete':complete}
        else:result[identity]=item
    return result


def match_slot(slot,segment,item):
    parsed=parse_slot(slot);meta=bound(item)
    if not parsed or not meta or normalize_title(parsed[0])!=normalize_title(meta['title']):return None
    quote=segment['quote'];facet=parsed[1]
    if (facet not in meta['facets'] or not is_body(quote,meta['title'])
            or sources.quote_span(item['excerpt'],quote) is None
            or not supports_facet(facet,quote)):
        return None
    if facet=='process' and not item.get('_workflow_process_complete'):return None
    return 'section_bound_body'
