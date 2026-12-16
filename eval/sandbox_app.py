"""Test-only ASGI wrapper; production imports main:app directly.

Set EVAL_CAPTURE_DIR to a private work directory. UUID sequence is deterministic
only in this wrapper, so restored DB fixtures can compare complete SSE bodies.
The captured prompt is the unmodified real answer_prompt return value.
"""
import itertools
import json
import os
from pathlib import Path
from uuid import UUID
import main

counter = itertools.count(1)
main.uuid4 = lambda: UUID(int=next(counter))
original = main.answer_prompt
capture_counter = itertools.count(1)


def capture(question, candidates, previous=()):
    prompt = original(question, candidates, previous)
    directory = Path(os.environ['EVAL_CAPTURE_DIR'])
    directory.mkdir(parents=True, exist_ok=True)
    # Full locators + span options, excluding private dependency dataclasses.
    rows = [{key: value for key, value in item.items() if not key.startswith('_')}
            for item in candidates.values()]
    path = directory / f'prompt-{next(capture_counter):03d}.json'
    path.write_text(json.dumps(dict(question=question,candidates=rows,model_input=prompt),ensure_ascii=False,indent=2),encoding='utf-8')
    return prompt


main.answer_prompt = capture
app = main.app
