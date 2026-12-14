"""질의 API Lambda (API Gateway HTTP API, Cognito JWT 인증)
POST /api/search     {query}                       arXiv 실시간 검색 + 목록 저장 + 수집 트리거
POST /api/chat       {question, paper_id?}         RAG 질의응답 (근거/출처 포함)
POST /api/summarize  {paper_id}                    목적/방법/결과/한계 구조화 요약
POST /api/cite       {paper_id, my_research}       인용문 초안
GET  /api/papers                                   저장된 논문 목록
GET  /api/history                                  내 대화 기록
"""
import hashlib
import json
import re
import os
import time

import boto3
from boto3.dynamodb.conditions import Key

from common import (arxiv_search, chats_tbl, chunks_tbl, get_paper, llm, papers_tbl,
                    save_paper_meta, to_json, vector_search)

COLLECT_FN = os.environ["COLLECT_FUNCTION"]
DAILY_LIMIT = int(os.environ.get("DAILY_LIMIT", "30"))
MAX_INPUT = 2000  # 입력 글자 수 제한 (토큰 폭탄 방지)
lam = boto3.client("lambda")
usage_tbl = boto3.resource("dynamodb").Table(os.environ["USAGE_TABLE"])

# ---------------------------------------------------------------- 모니터링 (CloudWatch EMF)
M = {}    # 요청 1건 동안 쌓는 지표 (RetrievalMs, LlmMs, TopScore, NoAnswer ...)
CTX = {}  # 로그에만 남길 정보 (질문, 출처 논문 등)
UNITS = {"Ms": "Milliseconds"}


def timed_llm(*a, **kw):
    t = time.time()
    try:
        return llm(*a, **kw)
    finally:
        M["LlmMs"] = M.get("LlmMs", 0) + round((time.time() - t) * 1000)
        M["LlmCalls"] = M.get("LlmCalls", 0) + 1


def timed_search(*a, **kw):
    t = time.time()
    hits = vector_search(*a, **kw)
    M["RetrievalMs"] = round((time.time() - t) * 1000)
    if hits:
        M["TopScore"] = hits[0]["score"]
        CTX["sources"] = [h["paper_id"] for h in hits]
    return hits


def emit_metrics(route, status, latency_ms, user):
    """CloudWatch Embedded Metric Format: 이 로그 한 줄이 그대로 사용자 지정 지표가 된다."""
    vals = {"Requests": 1, "LatencyMs": latency_ms,
            "Errors4xx": int(400 <= status < 500), "Errors5xx": int(status >= 500), **M}
    print(json.dumps({
        "_aws": {"Timestamp": int(time.time() * 1000), "CloudWatchMetrics": [{
            "Namespace": "ResearchMate",
            "Dimensions": [["Route"], []],
            "Metrics": [{"Name": k, "Unit": "Milliseconds" if k.endswith("Ms") else
                         ("None" if k == "TopScore" else "Count")} for k in vals],
        }]},
        "Route": route.rsplit("/", 1)[-1], "status": status,
        "user": hashlib.sha256((user or "-").encode()).hexdigest()[:10],
        **vals, **CTX,
    }, ensure_ascii=False, default=str))


def take_quota(user) -> bool:
    """사용자별 일일 호출 횟수를 원자적으로 1 증가. 한도 초과면 False."""
    day = time.strftime("%Y-%m-%d", time.gmtime())
    try:
        usage_tbl.update_item(
            Key={"pk": f"{user}#{day}"},
            UpdateExpression="ADD cnt :one SET expires_at = :exp",
            ConditionExpression="attribute_not_exists(cnt) OR cnt < :lim",
            ExpressionAttributeValues={":one": 1, ":lim": DAILY_LIMIT, ":exp": int(time.time()) + 172800},
        )
        return True
    except usage_tbl.meta.client.exceptions.ConditionalCheckFailedException:
        return False

GROUNDING = (
    "너는 연구 보조 AI '리서치메이트'다. 반드시 제공된 [근거] 안의 내용만 사용해 한국어로 답한다. "
    "근거가 질문과 관련이 없으면 '제공된 논문에서 확인할 수 없습니다.' 한 문장만 답하고, 다른 내용은 덧붙이지 않는다. "
    "각 문장 끝에 해당 근거 번호를 [1], [2] 형식으로 표시한다. 답변을 근거 번호 나열로 시작하지 않는다."
)
MIN_SCORE = 0.25  # 전체 검색 시 이보다 유사도가 낮으면 관련 논문 없음으로 판단 (LLM 호출 안 함)
HANGUL = re.compile(r"[가-힣]")
LEADING_CITES = re.compile(r"^\s*(\[\d+\]\s*,?\s*)+")


def resp(code, body):
    return {
        "statusCode": code,
        "headers": {"Content-Type": "application/json"},
        "body": json.dumps(body, ensure_ascii=False, default=to_json),
    }


def paper_brief(pid):
    p = get_paper(pid) or {}
    return {k: p.get(k) for k in ("paper_id", "title", "authors", "published", "url")}


def build_context(hits):
    blocks, sources = [], []
    for i, h in enumerate(hits, 1):
        meta = paper_brief(h["paper_id"])
        blocks.append(f"[{i}] (논문: {meta.get('title')})\n{h['text']}")
        sources.append({"n": i, **meta, "snippet": h["text"][:300], "score": h["score"]})
    return "\n\n".join(blocks), sources


# ---------------------------------------------------------------- handlers
def search(user, body):
    q = (body.get("query") or "").strip()
    if not q:
        return resp(400, {"error": "query 필요"})
    if HANGUL.search(q):  # arXiv는 영어 검색만 잘 됨 → 한국어 질의는 영어 키워드로 변환
        q = timed_llm("Translate the user's research topic into at most 4 English search words "
                "(e.g. 'retrieval augmented generation hallucination'). Output only the words.", q, max_tokens=30)
    papers = arxiv_search(q, min(int(body.get("max", 5)), 5))
    new = [p for p in papers if save_paper_meta(p)]
    if new:  # PDF 다운로드는 수집 Lambda에 비동기로 넘김 → S3 이벤트 → 임베딩
        lam.invoke(FunctionName=COLLECT_FN, InvocationType="Event",
                   Payload=json.dumps({"papers": new}).encode())
    for p in papers:
        p["status"] = (get_paper(p["paper_id"]) or {}).get("status", "pending")
    return resp(200, {"papers": papers, "keywords": q})


def chat(user, body):
    q = (body.get("question") or "").strip()
    if not q:
        return resp(400, {"error": "question 필요"})
    CTX["question"] = q[:200]
    M["NoAnswer"] = 0
    hits = timed_search(q, k=6, paper_id=body.get("paper_id"))
    if not hits:
        M["NoAnswer"] = 1
        return resp(200, {"answer": "아직 인덱싱된 논문이 없습니다. 먼저 논문을 검색해 수집해 주세요.", "sources": []})
    if not body.get("paper_id") and hits[0]["score"] < MIN_SCORE:  # 환각 방지: 관련 근거가 없으면 답변 생성 안 함
        M["NoAnswer"] = 1
        return resp(200, {"answer": "저장된 논문에서 이 질문과 관련된 내용을 찾지 못했습니다. "
                                    "왼쪽 검색창에서 관련 논문을 먼저 검색해 수집해 주세요.", "sources": []})
    ctx, sources = build_context(hits)
    answer = timed_llm(GROUNDING, f"[근거]\n{ctx}\n\n[질문]\n{q}")
    answer = LEADING_CITES.sub("", answer)  # 모델이 답변 앞에 [1][2].. 를 나열하는 경우 제거
    chats_tbl.put_item(Item={"user_id": user, "ts": int(time.time() * 1000), "mode": "chat",
                             "question": q, "answer": answer})
    return resp(200, {"answer": answer, "sources": sources})


def paper_text(pid, limit=14000):
    items = chunks_tbl.query(KeyConditionExpression=Key("paper_id").eq(pid))["Items"]
    items.sort(key=lambda x: int(x["idx"]))
    return "\n".join(i["text"] for i in items)[:limit]


def summarize(user, body):
    pid = body.get("paper_id")
    p = get_paper(pid) if pid else None
    if not p:
        return resp(404, {"error": "논문 없음"})
    text = paper_text(pid)
    if not text:
        return resp(409, {"error": "아직 인덱싱 중입니다. 잠시 후 다시 시도하세요."})
    prompt = (
        f"논문 제목: {p['title']}\n\n[논문 본문 일부]\n{text}\n\n"
        "위 논문을 아래 형식의 마크다운으로 요약하라. 본문에 근거가 없는 항목은 '본문에서 확인 불가'로 적는다.\n"
        "## 한 줄 요약\n## 연구 목적\n## 연구 방법\n## 주요 결과\n## 한계 및 향후 연구\n## 핵심 키워드"
    )
    summary = timed_llm("너는 논문을 정확하게 요약하는 연구 보조 AI다. 한국어로 답한다.", prompt)
    chats_tbl.put_item(Item={"user_id": user, "ts": int(time.time() * 1000), "mode": "summarize",
                             "question": p["title"], "answer": summary})
    return resp(200, {"summary": summary, "paper": paper_brief(pid)})


def cite(user, body):
    pid, mine = body.get("paper_id"), (body.get("my_research") or "").strip()
    p = get_paper(pid) if pid else None
    if not p or not mine:
        return resp(400, {"error": "paper_id, my_research 필요"})
    hits = timed_search(mine, k=4, paper_id=pid)
    ctx, sources = build_context(hits)
    authors = p.get("authors") or []
    ref = f"{', '.join(authors[:3])}{' et al.' if len(authors) > 3 else ''} ({p.get('published', '')[:4]}). {p['title']}. arXiv:{p.get('arxiv_id', pid)}."
    prompt = (
        f"[내 연구 설명]\n{mine}\n\n[인용할 논문]\n제목: {p['title']}\n참고문헌: {ref}\n\n[논문 근거]\n{ctx}\n\n"
        "다음을 마크다운으로 작성하라.\n"
        "## 연관성 분석 (내 연구와 이 논문이 어떤 지점에서 연결되는지, 근거 번호 표시)\n"
        "## 인용문 초안 (논문 본문에 넣을 수 있는 한국어 문장 2~3개, 영어 버전 1개, 저자-연도 표기)\n"
        "## 참고문헌 (APA)"
    )
    draft = timed_llm(GROUNDING, prompt)
    chats_tbl.put_item(Item={"user_id": user, "ts": int(time.time() * 1000), "mode": "cite",
                             "question": mine, "answer": draft})
    return resp(200, {"draft": draft, "reference": ref, "sources": sources})


def list_papers(user, body):
    items = papers_tbl.scan(Limit=200)["Items"]
    items.sort(key=lambda x: x.get("created_at", 0), reverse=True)
    return resp(200, {"papers": items})


def history(user, body):
    items = chats_tbl.query(KeyConditionExpression=Key("user_id").eq(user),
                            ScanIndexForward=False, Limit=30)["Items"]
    return resp(200, {"history": items})


LIMITED = {"POST /api/search", "POST /api/chat", "POST /api/summarize", "POST /api/cite"}

ROUTES = {
    "POST /api/search": search,
    "POST /api/chat": chat,
    "POST /api/summarize": summarize,
    "POST /api/cite": cite,
    "GET /api/papers": list_papers,
    "GET /api/history": history,
}


def health():
    """배포 확인용 (인증 불필요, LLM 호출 없음): 각 AWS 리소스 연결 상태."""
    checks = {}
    try:
        checks["dynamodb_papers"] = papers_tbl.scan(Select="COUNT", Limit=1000)["Count"]
    except Exception as e:  # noqa: BLE001
        checks["dynamodb_papers"] = f"error: {type(e).__name__}"
    try:
        r = boto3.client("s3").list_objects_v2(Bucket=os.environ["DOCS_BUCKET"], Prefix="papers/", MaxKeys=1000)
        checks["s3_pdfs"] = r.get("KeyCount", 0)
    except Exception as e:  # noqa: BLE001
        checks["s3_pdfs"] = f"error: {type(e).__name__}"
    ok = all(isinstance(v, int) for v in checks.values())
    return resp(200 if ok else 503, {
        "status": "ok" if ok else "degraded",
        "service": "ResearchMate",
        "region": os.environ.get("AWS_REGION"),
        "time": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "checks": checks,
    })


def handler(event, context):
    route = event.get("routeKey") or "-"
    if route == "GET /api/health":
        return health()
    M.clear(); CTX.clear()
    t = time.time()
    r = _handle(event, route)
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    emit_metrics(route, r["statusCode"], round((time.time() - t) * 1000), claims.get("sub"))
    return r


def _handle(event, route):
    fn = ROUTES.get(route)
    if not fn:
        return resp(404, {"error": f"unknown route {route}"})
    claims = event.get("requestContext", {}).get("authorizer", {}).get("jwt", {}).get("claims", {})
    user = claims.get("sub")
    if not user:
        return resp(401, {"error": "unauthorized"})
    try:
        body = json.loads(event.get("body") or "{}")
    except json.JSONDecodeError:
        body = {}
    if not isinstance(body, dict):
        body = {}
    for k in ("query", "question", "my_research", "paper_id"):
        if isinstance(body.get(k), str) and len(body[k]) > MAX_INPUT:
            return resp(400, {"error": f"{k}는 {MAX_INPUT}자 이하로 입력하세요"})
    if route in LIMITED and not take_quota(user):
        return resp(429, {"error": f"오늘 사용 한도({DAILY_LIMIT}회)를 초과했습니다. 내일 다시 시도하세요."})
    try:
        return fn(user, body)
    except Exception as e:  # noqa: BLE001
        print("ERROR", route, repr(e))  # 상세 내용은 CloudWatch 로그에만
        CTX["error"] = repr(e)[:300]
        return resp(500, {"error": "서버 오류가 발생했습니다."})
