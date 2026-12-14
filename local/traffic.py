"""운영 테스트용 트래픽 생성 + 답변 품질 측정 스크립트.

사용법:
  RM_URL=https://xxxx.cloudfront.net RM_TOKENS=토큰A,토큰B,토큰C python3 local/traffic.py 결과.json

- 토큰 A, B: 품질 측정용 질문 (사용자당 일일 한도 30회를 넘지 않게 나눠 보냄)
- 토큰 C: 일일 한도 초과(429) 확인용
- 정답 논문이 정해진 질문으로 검색 정확도(출처에 정답 논문이 있는지)를 계산
"""
import concurrent.futures as cf
import json
import os
import sys
import time
import urllib.error
import urllib.request

URL = os.environ["RM_URL"].rstrip("/")
TOK_A, TOK_B, TOK_C = os.environ["RM_TOKENS"].split(",")

# (질문, 정답 논문 ID) — 정답이 None이면 저장된 논문과 무관한 질문
QA = [
    ("Ragas는 RAG 파이프라인을 평가할 때 어떤 지표를 사용하나?", "2309.15217v2"),
    ("FAIR-RAG는 검색 결과를 반복적으로 개선하기 위해 어떤 절차를 거치나?", "2510.22344v1"),
    ("RAGPart와 RAGMask는 코퍼스 오염 공격을 어떻게 방어하나?", "2512.24268v1"),
    ("Evo-ViT에서 slow-fast 토큰 업데이트는 어떻게 동작하나?", "2108.01390v5"),
    ("ViTAEv2는 비전 트랜스포머에 inductive bias를 어떻게 도입했나?", "2202.10108v2"),
    ("Vicinity Attention은 어떻게 선형 복잡도를 달성하나?", "2206.10552v2"),
    ("CoALA 프레임워크에서 언어 에이전트의 의사결정 루프는 어떻게 구성되나?", "2309.02427v3"),
    ("LLM 에이전트를 파인튜닝할 때 실패한 예시(negative examples)를 어떻게 활용하나?", "2402.11651v2"),
    ("여러 AI 에이전트를 이용해 LLM을 평가하는 방법의 예비 결과는?", "2404.01023v1"),
    ("EVOR에서 검색 소스와 쿼리를 함께 진화시키는 이유는?", "2402.12317v2"),
    ("AR-RAG는 이미지 생성 중에 패치 단위 검색을 어떻게 활용하나?", "2506.06962v3"),
    ("NLP와 LLM 기반 RAG로 문헌 리뷰를 자동화하는 방법은?", "2411.18583v1"),
    ("웨어러블 기기로 사실 확인을 돕는 Factually 시스템은 어떻게 동작하나?", "2504.17204v1"),
    ("시간에 따라 변하는 네트워크를 클러스터링하는 방법은?", "1401.3516v1"),
    ("변화하는 네트워크에서 영향력 최대화 문제는 어떻게 푸나?", "1804.00802v2"),
    ("소형 언어 모델의 지속적인 지식 수명주기를 관리하는 Evolve 시스템의 구조는?", "2604.23424v1"),
    ("LLM으로 진화시킨 휴리스틱으로 동적 유연 잡샵 스케줄링을 하는 방법은?", "2603.27628v2"),
    ("거리 이미지에서 교통 표지판을 합성할 때 dense residual attention을 어떻게 쓰나?", "1809.01444v1"),
    ("ASI-Evolve는 AI 연구를 어떻게 가속하나?", "2603.29640v1"),
    ("자기 복제가 진화 가능성을 의미하는가?", "1507.01903v1"),
    ("양자 컴퓨터의 오류 정정 기법에는 무엇이 있나?", None),
    ("김치 발효에 관여하는 미생물은?", None),
    ("블록체인 합의 알고리즘의 종류는?", None),
]

results = []


def call(name, method, path, body=None, token=None, expect=None):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    req = urllib.request.Request(URL + path, data=data, method=method, headers=headers)
    t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=40) as r:
            code, raw = r.status, r.read()
    except urllib.error.HTTPError as e:
        code, raw = e.code, e.read()
    except Exception as e:  # noqa: BLE001
        code, raw = 0, str(e).encode()
    sec = round(time.time() - t, 2)
    try:
        d = json.loads(raw)
    except Exception:  # noqa: BLE001
        d = raw.decode(errors="replace")[:300]
    rec = {"name": name, "path": path, "status": code, "sec": sec, "expect": expect, "body": body, "resp": d}
    results.append(rec)
    print(f"{code:>3} {sec:>6}s  {name}")
    return rec


def main(out):
    # 1) 품질 측정 질문 (A, B 계정에 나눠서)
    for i, (q, gold) in enumerate(QA):
        call(f"chat: {q[:40]}", "POST", "/api/chat", {"question": q}, TOK_A if i % 2 == 0 else TOK_B, expect=gold)
        time.sleep(0.7)
    call("chat(논문지정): CoALA 메모리", "POST", "/api/chat",
         {"question": "이 논문의 메모리 구성 요소는?", "paper_id": "2309.02427v3"}, TOK_A, expect="2309.02427v3")
    call("chat(논문지정): Ragas 평가 지표", "POST", "/api/chat",
         {"question": "faithfulness 지표는 어떻게 계산하나?", "paper_id": "2309.15217v2"}, TOK_B, expect="2309.15217v2")
    for pid in ("2309.15217v2", "2510.22344v1"):
        call(f"summarize: {pid}", "POST", "/api/summarize", {"paper_id": pid}, TOK_A)
    call("cite: Ragas", "POST", "/api/cite", {"paper_id": "2309.15217v2",
         "my_research": "arXiv 논문 RAG 챗봇의 답변 품질을 자동으로 평가하는 방법을 연구한다."}, TOK_B)
    for q in ("retrieval augmented generation evaluation", "비전 트랜스포머 경량화"):
        call(f"search: {q}", "POST", "/api/search", {"query": q, "max": 3}, TOK_B)
        time.sleep(3)

    # 2) 오류 시나리오
    for _ in range(3):
        call("오류: 토큰 없음", "POST", "/api/chat", {"question": "test"}, None)
    call("오류: 입력 2001자", "POST", "/api/chat", {"question": "가" * 2001}, TOK_A)
    call("오류: 없는 논문 요약", "POST", "/api/summarize", {"paper_id": "0000.00000v1"}, TOK_A)
    call("오류: 인덱싱 미완료 논문 요약", "POST", "/api/summarize", {"paper_id": "2611.23942v1"}, TOK_A)

    # 3) 일일 한도 초과 (C 계정, 근거 없는 질문 → LLM 호출 없이 빠르게 처리)
    for i in range(32):
        call(f"한도 테스트 {i + 1}", "POST", "/api/chat", {"question": "블록체인 합의 알고리즘"}, TOK_C)
        time.sleep(0.6)

    # 4) 순간 폭주 (API Gateway 스로틀링: 초당 2건, 버스트 5)
    with cf.ThreadPoolExecutor(20) as ex:
        list(ex.map(lambda i: call(f"폭주 {i + 1}", "GET", "/api/papers", None, TOK_A), range(20)))

    json.dump(results, open(out, "w"), ensure_ascii=False, indent=1)
    print(f"\n저장: {out} ({len(results)}건)")


if __name__ == "__main__":
    main(sys.argv[1] if len(sys.argv) > 1 else "traffic_result.json")
