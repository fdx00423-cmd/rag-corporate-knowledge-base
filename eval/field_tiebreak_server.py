"""Log the two target model calls without changing their inputs or outputs."""
import hashlib
import json
import os
from pathlib import Path
import sys
from datetime import datetime, timezone

sys.path.insert(0,str(Path(__file__).resolve().parents[1]/'backend'))
import main
import uvicorn

original=main.stream_evidence_model
target=json.loads(os.environ['TIEBREAK_TARGET'])
destination=Path(os.environ['TIEBREAK_MODEL_LOG'])


async def capture(prompt, candidates, **kwargs):
    question=json.loads(prompt[1][1]).get('original_question')
    if question!=target['question']:
        return await original(prompt,candidates,**kwargs)
    schema=kwargs.get('response_format') or main.evidence_response_format(candidates)
    inputs=dict(prompt=prompt,response_format=schema,stream_usage=kwargs.get('stream_usage',False))
    fingerprint=hashlib.sha256(json.dumps(inputs,ensure_ascii=False).encode()).hexdigest()
    raw,used=await original(prompt,candidates,**kwargs)
    with destination.open('a',encoding='utf8') as output:
        output.write(json.dumps(dict(case_id=target['id'],captured_at=datetime.now(timezone.utc).isoformat(),
            inputs=inputs,input_sha256=fingerprint,candidates=candidates,raw=raw,reported_tokens=used),
            ensure_ascii=False,default=str)+'\n')
    return raw,used


main.stream_evidence_model=capture
uvicorn.run(main.app,host='127.0.0.1',port=18095)
