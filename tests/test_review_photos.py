"""사전 점검(검수관 Claude)과 사진 라이브러리 — 실제 API 대신 가짜 응답으로."""
import json
import shutil
import sys
import types
from pathlib import Path

import pytest

from naver_growth import copygen, photos, reviewer
from naver_growth.config import load_config
from naver_growth.db import DB

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture
def cfg_db(tmp_path):
    shutil.copy(ROOT / "config.yaml", tmp_path / "config.yaml")
    cfg = load_config(tmp_path / "config.yaml")
    return cfg, DB(cfg.db_path)


def _fake_anthropic(monkeypatch, payload, captured):
    class M:
        def create(self, **kw):
            captured.update(kw)
            return types.SimpleNamespace(stop_reason="end_turn",
                                         usage=types.SimpleNamespace(input_tokens=100, output_tokens=100),
                                         content=[types.SimpleNamespace(type="text", text=json.dumps(payload, ensure_ascii=False))])

    class C:
        def __init__(self, *a, **k):
            self.beta = types.SimpleNamespace(messages=M())
            self.messages = M()
    monkeypatch.setitem(sys.modules, "anthropic", types.SimpleNamespace(Anthropic=C))


def test_review_pass_fix_reject(cfg_db, monkeypatch):
    """(선택 기능) 별도 검수 호출을 켰을 때."""
    from naver_growth import llm
    cfg, db = cfg_db
    llm.configure(db)
    cfg.secrets["ANTHROPIC_API_KEY"] = "x"
    cfg.raw["copygen"]["separate_review"] = True
    V = copygen.Variant
    vs = [V("헬스 처음이라 막막하면", "상담부터 움직임 확인까지 1:1로 알려드려요", "h", "claude"),
          V("하양 PT 무료", "무료로 PT 받아보세요", "h", "claude"),
          V("하양 최상의 PT", "누구나 살 빠지는 PT", "h", "claude")]
    payload = {"reviews": [
        {"index": 0, "verdict": "pass", "risk": "low", "issues": [], "revised_headline": vs[0].headline,
         "revised_description": vs[0].description, "photo_id": "abcd1234", "photo_reason": "1:1 수업 장면"},
        {"index": 1, "verdict": "fix", "risk": "medium", "issues": ["'무료' 조건(등록 전 체험) 누락"],
         "revised_headline": "하양 PT 무료체험", "revised_description": "등록 전 무료 체험 PT, 상담 후 결정하세요",
         "photo_id": "", "photo_reason": ""},
        {"index": 2, "verdict": "reject", "risk": "high", "issues": ["감량 효과 보장 표현"],
         "revised_headline": "", "revised_description": "", "photo_id": "zzz", "photo_reason": ""},
    ]}
    cap = {}
    _fake_anthropic(monkeypatch, payload, cap)
    cat = [{"id": "abcd1234", "path": "photos/a.jpg", "description": "1:1 수업", "themes": ["1:1 수업 장면"], "quality": 4}]
    passed, notes = reviewer.review(cfg, vs, cat, cfg.get("copygen.banned_words"), set())
    assert [v.headline for v, _ in passed] == ["헬스 처음이라 막막하면", "하양 PT 무료체험"]
    assert passed[0][1]["photo_id"] == "abcd1234"
    assert passed[1][1]["original"].startswith("하양 PT 무료")       # 수정 전 문구 기록
    assert any("사전 점검 탈락" in n for n in notes)
    assert "<brand_notes>" in cap["messages"][0]["content"] and "업종 특화 규칙" in cap["system"]


def test_self_review_from_generation_needs_no_extra_call(cfg_db, monkeypatch):
    """기본: 생성 호출 안의 자체 점검을 써서 검수 호출 0회."""
    from naver_growth import llm
    cfg, db = cfg_db
    llm.configure(db)
    cfg.secrets["ANTHROPIC_API_KEY"] = "x"
    cap = {}
    _fake_anthropic(monkeypatch, {"reviews": []}, cap)
    v = copygen.Variant("헬스 처음이라 막막하면", "상담부터 움직임 확인까지", "h", "claude",
                        review={"risk": "low", "issues": [], "checked_by": "claude-self", "photo_id": ""})
    hi = copygen.Variant("하양 PT", "상담 가능", "h", "claude",
                         review={"risk": "high", "issues": ["근거 없는 주장"], "checked_by": "claude-self", "photo_id": ""})
    passed, notes = reviewer.review(cfg, [v, hi], [], cfg.get("copygen.banned_words"), set())
    assert cap == {}                                   # Claude 추가 호출 없음
    assert [x.headline for x, _ in passed] == ["헬스 처음이라 막막하면"]   # 반려 위험 높은 건 버림
    assert any("사전 점검 탈락" in n for n in notes)


def test_review_fix_must_still_pass_rules(cfg_db, monkeypatch):
    from naver_growth import llm
    cfg, db = cfg_db
    llm.configure(db)
    cfg.secrets["ANTHROPIC_API_KEY"] = "x"
    cfg.raw["copygen"]["separate_review"] = True
    v = copygen.Variant("하양 PT", "설명", "h", "claude")
    payload = {"reviews": [{"index": 0, "verdict": "fix", "risk": "low", "issues": ["x"],
                            "revised_headline": "하양 최고 PT→체험", "revised_description": "설명",
                            "photo_id": "", "photo_reason": ""}]}
    _fake_anthropic(monkeypatch, payload, {})
    passed, notes = reviewer.review(cfg, [v], [], cfg.get("copygen.banned_words"), set())
    assert passed == [] and any("규칙 검사 탈락" in n for n in notes)   # 고친 문구에 금지어·기호 → 버림


def test_review_without_key_is_rules_only(cfg_db):
    cfg, db = cfg_db
    cfg.secrets["ANTHROPIC_API_KEY"] = None
    passed, _ = reviewer.review(cfg, [copygen.Variant("하양 PT", "설명", "h", "t")], [], [], set())
    assert passed[0][1]["checked_by"] == "rules"


def test_photo_scan_caches_and_filters(cfg_db):
    from PIL import Image
    cfg, db = cfg_db
    folder = cfg.base_dir / "photos"
    folder.mkdir(exist_ok=True)
    Image.new("RGB", (40, 30), "white").save(folder / "gym.jpg")
    Image.new("RGB", (40, 30), "black").save(folder / "member_face.jpg")
    calls = []

    def fake_eval(c, path):
        calls.append(path.name)
        if "face" in path.name:
            return {"description": "회원 얼굴", "themes": ["1:1 수업 장면"], "quality": 4,
                    "issues": ["얼굴이 알아보이는 회원 — 초상권 동의 필요"], "blocking": True}
        return {"description": "밝은 운동 공간", "themes": ["시설 전경", "기구"], "quality": 4, "issues": [], "blocking": False}

    photos.scan(cfg, db, evaluator=fake_eval)
    cat = photos.catalog(db)
    assert [p["path"] for p in cat] == ["photos/gym.jpg"]          # 얼굴 사진은 추천 안 함
    photos.scan(cfg, db, evaluator=fake_eval)
    assert len(calls) == 2                                          # 같은 사진은 다시 평가 안 함(비용 절약)
    (folder / "gym.jpg").unlink()
    photos.scan(cfg, db, evaluator=fake_eval)
    assert photos.catalog(db) == []                                 # 지운 사진은 추천 목록에서 빠짐


def test_issue_body_shows_review_and_photo(cfg_db, monkeypatch):
    from naver_growth import github_ops
    cfg, db = cfg_db
    monkeypatch.setenv("GITHUB_REPOSITORY", "boss/ads")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "boss")
    pid = db.add_proposal(adgroup_id="g", adgroup_name="파워링크", headline="하양 PT 무료체험",
                          description="등록 전 무료 체험 PT", hypothesis="h", reason="r", source="claude",
                          review=json.dumps({"verdict": "fix", "risk": "medium", "issues": ["무료 조건 누락"],
                                             "checked_by": "claude", "original": "하양 PT 무료 / 무료로 PT"}),
                          photo=json.dumps({"path": "photos/gym.jpg", "reason": "운동 공간"}))
    body = github_ops.issue_body(cfg, db, db.proposal(pid))
    assert "사전 점검" in body and "🟡 보통" in body and "~~하양 PT 무료 / 무료로 PT~~" in body
    assert "https://github.com/boss/ads/blob/main/photos/gym.jpg?raw=true" in body


def test_generated_card_image_for_proposal(cfg_db, monkeypatch):
    from PIL import Image
    from naver_growth import github_ops, imagegen
    cfg, db = cfg_db
    cfg.secrets["ANTHROPIC_API_KEY"] = "x"
    spec = {"headline": "하양 최고 PT", "subline": "한 달 10kg 감량", "badge": "등록 전 무료 체험",
            "palette": "navy", "icon": "play", "reason": "영상 피드백 강조"}
    _fake_anthropic(monkeypatch, spec, {})
    pid = db.add_proposal(adgroup_id="g", adgroup_name="파워링크", headline="수업 후 운동 영상 제공",
                          description="혼자 운동할 때도 영상과 피드백을 드려요", hypothesis="h", reason="r", source="claude")
    info = imagegen.make_for_proposal(cfg, db, pid, cfg.get("copygen.banned_words"))
    img = Image.open(cfg.db_path.parent / info["path"])
    assert img.size == (1200, 1200)
    # 금지어(최고)·감량 수치(kg)가 든 카드 문구는 버리고, 이미 점검을 통과한 소재 문구로 통째로 대체
    assert info["spec"]["headline"] == "수업 후 운동 영상 제공"           # 단어 중간에서 자르지 않음
    assert info["spec"]["subline"] == "혼자 운동할 때도 영상과 피드백을 드려요"
    assert "최고" not in json.dumps(info) and "kg" not in json.dumps(info)
    monkeypatch.setenv("GITHUB_REPOSITORY", "boss/ads")
    monkeypatch.setenv("GITHUB_REPOSITORY_OWNER", "boss")
    body = github_ops.issue_body(cfg, db, db.proposal(pid))
    assert "실제 매장 사진 아님" in body
    assert f"https://github.com/boss/ads/blob/autopilot-data/creatives/proposal-{pid}.png?raw=true" in body


def test_image_size_follows_existing_extension(cfg_db):
    from naver_growth import imagegen
    cfg, db = cfg_db
    db.kv_set("ad_extensions:g", json.dumps([{"type": "POWER_LINK_IMAGE", "width": 1200, "height": 628}]))
    assert imagegen.image_size(db, "g") == (2292, 1200)     # 비율은 같게, 짧은 변 1200px
    assert imagegen.image_size(db, "other") == (1200, 1200)
