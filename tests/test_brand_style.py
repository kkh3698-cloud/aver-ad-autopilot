"""플레이스 스타일 → 광고 이미지 (네이버 접속 없이 가짜 대표 사진으로)."""
import io
import json
import shutil
from pathlib import Path

import pytest
from PIL import Image, ImageDraw

from naver_growth import brand_style, imagegen
from naver_growth.config import load_config
from naver_growth.db import DB

ROOT = Path(__file__).resolve().parent.parent


def _jpeg(color_main, color_floor=(92, 64, 42)) -> bytes:
    im = Image.new("RGB", (800, 600), color_main)
    ImageDraw.Draw(im).rectangle([0, 420, 800, 600], fill=color_floor)
    buf = io.BytesIO()
    im.save(buf, "JPEG")
    return buf.getvalue()


@pytest.fixture
def cfg_db(tmp_path):
    shutil.copy(ROOT / "config.yaml", tmp_path / "config.yaml")
    cfg = load_config(tmp_path / "config.yaml")
    return cfg, DB(cfg.db_path)


def test_palette_follows_place_tone():
    dark = brand_style.extract_palette(_jpeg((25, 24, 22)))
    bright = brand_style.extract_palette(_jpeg((235, 232, 226), (200, 190, 175)))
    assert dark["fg"] == [255, 255, 255] and sum(dark["bg1"]) < 150        # 어두운 매장 → 어두운 카드
    assert bright["fg"] == [30, 30, 30] and sum(bright["bg1"]) > 500       # 밝은 매장 → 밝은 카드


def test_build_uses_place_photo_and_caches(cfg_db):
    cfg, db = cfg_db
    calls = []

    def fetcher(pid):
        calls.append(pid)
        return _jpeg((25, 24, 22)), "네이버 플레이스 대표 사진"

    def mood(c, data):
        return {"mood": "블랙·우드 톤의 프라이빗한 분위기", "keywords": ["미니멀"], "layout": "photo",
                "photo_ok": True, "photo_issues": [], "text_side": "left"}

    out = brand_style.build(cfg, db, fetcher=fetcher, mood_fn=mood)
    st = brand_style.get(db)
    assert calls == [cfg.get("business.place_id")] and "블랙" in out[0]
    assert (cfg.db_path.parent / st["image"]).exists()
    assert brand_style.build(cfg, db, fetcher=fetcher, mood_fn=mood) == []   # 30일 안에는 다시 안 가져옴
    assert len(calls) == 1


def test_repo_brand_photo_overrides_place(cfg_db):
    cfg, db = cfg_db
    (cfg.base_dir / "photos").mkdir(exist_ok=True)
    (cfg.base_dir / "photos" / "brand.jpg").write_bytes(_jpeg((235, 232, 226), (200, 190, 175)))
    brand_style.build(cfg, db, fetcher=lambda pid: pytest.fail("플레이스를 가져오면 안 됨"),
                      mood_fn=lambda c, d: {"mood": "밝은", "keywords": [], "layout": "color", "photo_ok": True,
                                            "photo_issues": [], "text_side": "left"})
    assert "직접 지정" in brand_style.get(db)["origin"]


def test_ad_image_uses_place_photo_background(cfg_db):
    cfg, db = cfg_db
    brand_style.build(cfg, db, fetcher=lambda pid: (_jpeg((25, 24, 22)), "네이버 플레이스 대표 사진"),
                      mood_fn=lambda c, d: {"mood": "블랙 톤", "keywords": [], "layout": "photo", "photo_ok": True,
                                            "photo_issues": [], "text_side": "left"})
    pid = db.add_proposal(adgroup_id="g", adgroup_name="파워링크", headline="헬스 처음이라 막막하면",
                          description="상담부터 움직임 확인까지 1:1로", hypothesis="h", reason="r", source="t")
    info = imagegen.make_for_proposal(cfg, db, pid, cfg.get("copygen.banned_words"))
    assert info["style"] == "place_photo" and "블랙" in info["mood"]
    assert Image.open(cfg.db_path.parent / info["path"]).size == (1200, 1200)
    # 사진에 문제가 있으면 배경으로 쓰지 않고 색감만
    st = brand_style.get(db)
    db.kv_set("brand_style", json.dumps(dict(st, photo_ok=False)))
    info2 = imagegen.make_for_proposal(cfg, db, pid, cfg.get("copygen.banned_words"))
    assert info2["style"] == "place_colors"


def test_place_fetch_failure_falls_back(cfg_db):
    cfg, db = cfg_db
    out = brand_style.build(cfg, db, fetcher=lambda pid: None)
    assert "가져오지 못해" in out[0] and brand_style.get(db) is None
