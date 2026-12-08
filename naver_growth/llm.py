"""Claude 호출 창구 — 모든 호출이 여기를 지나며 비용을 기록하고 월 예산을 지킨다.

비용 아끼는 장치
 - 기본 모델 Claude Haiku 5.5 ($0.10 입력 / $0.50 출력, 100만 토큰당 · 프롬프트 10만 토큰 이하 기준)
 - effort low + (Haiku 에서) 생각 단계 끄기 → 출력 토큰 최소
 - 실행 1회 호출 수 상한, 월 예산 상한 (넘으면 Claude 없이 기본 문구·규칙 검사로 동작)
 - 응답의 실제 토큰 수(usage)로 비용을 계산해 DB 에 월별 누적
"""
from __future__ import annotations

import json
from datetime import date

# 100만 토큰당 (입력, 출력) 달러 — 2026-11 기준 표. 바뀌면 여기만 고치면 된다.
PRICES = {
    "claude-haiku-5-5": (0.10, 0.50),
    "claude-sonnet-5-5": (2.00, 10.00),
    "claude-opus-5-5": (4.00, 20.00),
}
DEFAULT_MODEL = "claude-haiku-5-5"

_db = None
_calls_this_run = 0


class BudgetExceeded(RuntimeError):
    pass


def configure(db) -> None:
    global _db, _calls_this_run
    _db, _calls_this_run = db, 0


def _key() -> str:
    return f"llm_spend:{date.today():%Y-%m}"


def spent(db=None) -> dict:
    db = db or _db
    if db is None:
        return {"usd": 0.0, "calls": 0, "in": 0, "out": 0}
    return json.loads(db.kv_get(_key(), "null") or "null") or {"usd": 0.0, "calls": 0, "in": 0, "out": 0}


def available(cfg) -> bool:
    """키가 있고, 예산·호출 수 한도 안이면 True."""
    if cfg.demo or not cfg.secrets.get("ANTHROPIC_API_KEY"):
        return False
    if _calls_this_run >= cfg.get("budget.max_calls_per_run", 4):
        return False
    return spent()["usd"] < cfg.get("budget.monthly_usd", 2.5)


def _record(model: str, usage) -> float:
    pin, pout = PRICES.get(model, PRICES["claude-opus-5-5"])   # 모르는 모델은 비싼 쪽으로 계산 (안전)
    tin = (getattr(usage, "input_tokens", 0) or 0) + (getattr(usage, "cache_creation_input_tokens", 0) or 0)
    tout = getattr(usage, "output_tokens", 0) or 0
    cost = tin * pin / 1e6 + tout * pout / 1e6
    if _db is not None:
        s = spent()
        s = {"usd": round(s["usd"] + cost, 6), "calls": s["calls"] + 1, "in": s["in"] + tin, "out": s["out"] + tout}
        _db.kv_set(_key(), json.dumps(s))
    return cost


def call(cfg, *, content, schema: dict, system: str | None = None, max_tokens: int = 1500) -> dict:
    """구조화 출력(JSON) 한 번 호출. 예산 밖이면 BudgetExceeded."""
    global _calls_this_run
    if not available(cfg):
        raise BudgetExceeded(f"Claude 예산/호출 한도 (이번 달 ${spent()['usd']:.3f} / ${cfg.get('budget.monthly_usd', 2.5)})")
    import anthropic
    model = cfg.get("copygen.model") or DEFAULT_MODEL
    kw = dict(model=model, max_tokens=max_tokens,
              output_config={"effort": cfg.get("budget.effort", "low"),
                             "format": {"type": "json_schema", "schema": schema}},
              messages=[{"role": "user", "content": content}])
    if system:
        kw["system"] = system
    if model.startswith("claude-haiku"):
        kw["thinking"] = {"type": "disabled"}       # Haiku 5.5 는 effort low 에서 끌 수 있음 → 출력 토큰 절약
    _calls_this_run += 1
    resp = anthropic.Anthropic().messages.create(**kw)
    _record(model, resp.usage)
    if resp.stop_reason in ("refusal", "max_tokens"):
        raise RuntimeError(f"Claude 응답 중단: {resp.stop_reason}")
    return json.loads(next(b.text for b in resp.content if b.type == "text"))
