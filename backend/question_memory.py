"""Previously asked questions scoped to a user, knowledge base and department."""

import re

import chat_intent


CONTINUATION = re.compile(r"^(?:接着上次|继续上次|延续上次|接着之前|继续之前)(?:的问题)?[，,。:：\s]*")


def continuation(question):
    return CONTINUATION.match(question) is not None


def question_history(connection, kb_id, user_id, *, exclude=None, search="", limit=30, message_id=None):
    pattern = "%" + search.casefold().replace("!", "!!").replace("%", "!%").replace("_", "!_") + "%"
    rows = connection.execute("""
        SELECT q.id,q.content,q.asked_at,q.conversation_id
        FROM messages q JOIN conversations c ON c.id=q.conversation_id JOIN users u ON u.id=c.user_id
        WHERE c.kb_id=? AND c.user_id=? AND q.role='user' AND q.status='done'
          AND ((u.department IS NULL AND q.question_department IS NULL) OR q.question_department=u.department)
          AND (? IS NULL OR c.id<>?) AND (? IS NULL OR q.id=?) AND LOWER(q.content) LIKE ? ESCAPE '!'
        ORDER BY q.id DESC LIMIT 200
    """, (kb_id, user_id, exclude, exclude, message_id, message_id, pattern))
    seen, results = set(), []
    for row in rows:
        content = row["content"].strip()
        fingerprint = " ".join(content.casefold().split())
        if not content or fingerprint in seen or continuation(content) or chat_intent.classify(content) is not None:
            continue
        seen.add(fingerprint)
        results.append({"id": row["id"], "content": content, "asked_at": row["asked_at"], "conversation_id": row["conversation_id"]})
        if len(results) >= limit:
            break
    return results


def continuing_context(connection, conversation, user_id, explicit):
    kb_id, conversation_id = conversation["kb_id"], conversation["id"]
    anchor = conversation["memory_question_id"]
    if anchor is not None:
        scoped = question_history(connection, kb_id, user_id, exclude=conversation_id, limit=1, message_id=anchor)
        if scoped:
            return scoped
    if not explicit:
        return []
    latest = question_history(connection, kb_id, user_id, exclude=conversation_id, limit=1)
    if latest:
        connection.execute("UPDATE conversations SET memory_question_id=? WHERE id=?", (latest[0]["id"], conversation_id))
    return latest


def expand(question, recent):
    request = CONTINUATION.match(question)
    if not request:
        return question, False
    suffix = question[request.end():].strip()
    if not recent:
        return suffix or question, True
    prior = recent[-1]["content"][:300]
    return f"{prior}\n继续追问：{suffix}" if suffix else prior, True


def current_request(question, retrieval_query, inherited):
    """Resolve only the current request from retrieval's history rewrite.

    The generation prompt receives this one standalone request, never a list
    of previous questions or a concatenation of old and new requests.
    """
    if not inherited:
        return question
    if '\n补充条件：' in retrieval_query:
        prior, condition = retrieval_query.rsplit('\n补充条件：', 1)
        return condition + ' ' + prior
    current = CONTINUATION.sub('', question).strip()
    if not current:
        return retrieval_query
    if re.match(r'^(?:还有|另外|以及)', current):
        return re.sub(r'^(?:还有|另外|以及)[，,\s]*', '', current)
    prior = retrieval_query.splitlines()[0]
    current = re.sub(r'^(?:那个|这个|那|这)[，,\s]*', '', current)
    if re.search(r'其他城市|其它城市', current) and '一线城市' in prior:
        return prior.replace('一线城市', '其他城市')
    if not re.search(r'如何|怎么|哪些|什么|多少|多久|何时|是否|能否', current):
        topic = current.strip('呢吗？?。 ')
        return topic + '的' + prior
    previous_topic = re.split(r'[，,；;？?]', prior)[-1] or prior
    previous_topic = re.sub(r'如何|怎么|要准备|需要|哪些|什么|多少|多久|回来|请问', '', previous_topic)
    return previous_topic.strip('？?。 ') + current
