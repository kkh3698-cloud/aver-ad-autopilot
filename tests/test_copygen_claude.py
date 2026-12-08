"""Claude 경로: 한 번의 호출(문구+자체 점검+카드 문구), 저비용 설정, 월 예산 장치 — 실제 API 없이 확인."""
import json
import shutil
import sys
import types
from pathlib import Path

from naver_growth import copygen, llm
from naver_growth.config import load_config
from naver_growth.db import DB

ROOT = Path(__file__).resolve().parent.parent


def _v(headline, description, risk="low", issues=None, **card):
    return {"headline": headline, "description": description, "pattern": "시간 효율", "hypothesis": "시간 편의",
            "inspired_by": card.pop("ids", [11]), "risk": risk, "issues": issues or [],
            "card_headline": card.get("ch", headline), "card_subline": card.get("cs", description),
            "card_badge": card.get("cb", ""), "card_icon": "play", "photo_id": ""}


def _fake(monkeypatch, payload, calls, usage=(900, 600)):
    class M:
        def create(self, **kw):
            calls.append(kw)
            return types.SimpleNamespace(
                stop_reason="end_turn", usage=types.SimpleNamespace(input_tokens=usage[0], output_tokens=usage[1]),
                content=[types.SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))])

    class C:
        def __init__(self, *a, **k):
            self.messages = M()
            self.beta = types.SimpleNamespace(messages=M())
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=C))


def _cfg(tmp_path):
    shutil.copy(ROOT / "config.yaml", tmp_path / "config.yaml")
    cfg = load_config(tmp_path / "config.yaml")
    cfg.secrets["ANTHROPIC_API_KEY"] = "test"
    db = DB(cfg.db_path)
    llm.configure(db)
    return cfg, db


REFS = [{"id": 11, "source": "youtube", "metric_label": "조회수 120만", "title": "퇴근 후 1시간 컷트 브이로그",
         "snippet": "직장인 퇴근 후 방문 루틴을 보여주는 영상입니다"}]


def test_one_call_cheap_settings_and_card(tmp_path, monkeypatch):
    cfg, db = _cfg(tmp_path)
    calls = []
    payload = {"variants": [
        _v("헬스 처음이라 막막하면", "상담부터 움직임 확인까지 1:1로 알려드려요", cb="등록 전 무료 체험", ids=[11, 999]),
        _v("하양 최고 PT", "금지어 포함이라 탈락해야 함"),
        _v("가" * 20, "제목이 길어서 탈락"),
        _v("퇴근 루틴 PT", "직장인 퇴근 후 방문 루틴을 보여주는 영상"),
    ]}
    _fake(monkeypatch, payload, calls)
    past = [{"text": "수업 후 운동 영상 제공 / ...", "result": "그룹 평균보다 높음"}]
    ok, rejected, _ = copygen.generate(cfg, "파워링크", [], [], set(), n=2, refs=REFS, past=past)

    assert len(calls) == 1                                       # 문구·점검·카드를 한 번에
    kw = calls[0]
    assert kw["model"] == "claude-haiku-5-5"                     # 가장 저렴한 모델
    assert kw["thinking"] == {"type": "disabled"} and kw["output_config"]["effort"] == "low"
    assert kw["max_tokens"] <= 1500
    assert "fallbacks" not in kw                                  # Haiku 는 서버 폴백 없음
    msg = kw["messages"][0]["content"]
    assert "퇴근 후 1시간" in msg and "직장인 퇴근 후 방문 루틴" not in msg   # 참고 콘텐츠는 제목만 (입력 토큰 절약)
    assert "past_tests" in msg and "그룹 평균보다 높음" in msg
    assert ok[0].headline == "헬스 처음이라 막막하면" and ok[0].inspired_by == [11]
    assert ok[0].review["checked_by"] == "claude-self" and ok[0].card["badge"] == "등록 전 무료 체험"
    assert any("금지어" in r for r in rejected) and any("제목" in r for r in rejected)
    assert any("연속 일치" in r for r in rejected)                 # 원문 베끼기 탈락 (요약은 안 보내도 검사는 함)
    s = llm.spent(db)
    assert s["calls"] == 1 and abs(s["usd"] - (900 * 0.10 + 600 * 0.50) / 1e6) < 1e-9   # 실제 토큰으로 비용 기록


def test_budget_guard_stops_calls(tmp_path, monkeypatch):
    cfg, db = _cfg(tmp_path)
    calls = []
    _fake(monkeypatch, {"variants": [_v("헬스 처음이라 막막하면", "상담부터 움직임 확인까지")]}, calls)
    db.kv_set(llm._key(), json.dumps({"usd": 2.6, "calls": 99, "in": 0, "out": 0}))   # 이번 달 예산 소진
    ok, rejected, _ = copygen.generate(cfg, "파워링크", [], [], set(), n=1, refs=REFS)
    assert calls == []                                            # Claude 를 부르지 않음
    assert ok and ok[0].source == "template"                      # 무료 기본 문구로 대체


def test_max_calls_per_run(tmp_path, monkeypatch):
    cfg, db = _cfg(tmp_path)
    cfg.raw.setdefault("budget", {})["max_calls_per_run"] = 1
    calls = []
    _fake(monkeypatch, {"variants": [_v("헬스 처음이라 막막하면", "상담부터 움직임 확인까지")]}, calls)
    copygen.generate(cfg, "a", [], [], set(), n=1, refs=REFS)
    copygen.generate(cfg, "b", [], [], set(), n=1, refs=REFS)
    assert len(calls) == 1
