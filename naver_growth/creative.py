"""소재 분석 + 교체 제안 생성. 네이버 계정은 건드리지 않고 proposals 테이블에 '승인 대기'로만 쌓는다."""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta

from . import copygen
from .naver_ads import TEXT_AD_TYPES
from .stats import choose_objective, prob_best
from .sync import managed_adgroups

OPEN = ["pending", "approved", "applied"]


def _age_days(row, today: date) -> int:
    try:
        reg = (json.loads(row["meta"] or "{}") or {}).get("regTm") or row["created_at"]
        return (today - datetime.fromisoformat(str(reg)[:19]).date()).days
    except Exception:
        return 999


def analyze_group(cfg, db, gid: str, today: date) -> dict:
    c = cfg.get("ads.creative", {}) or {}
    since = (today - timedelta(days=c.get("lookback_days", 14))).isoformat()
    ads = db.entities("ad", gid)
    active = [a for a in ads if a["status"] == "active"]
    pending = [a for a in ads if a["status"] == "pending"]
    stats = {a["entity_id"]: db.stats_window(a["entity_id"], since) for a in ads}
    objective = choose_objective(sum(stats[a["entity_id"]]["clk"] for a in active),
                                 sum(stats[a["entity_id"]]["conv"] for a in active),
                                 c.get("min_conversions_for_cvr", 20))
    arms = {a["entity_id"]: (int(stats[a["entity_id"]]["imp"]),
                             stats[a["entity_id"]]["conv"] if objective == "conv_per_imp"
                             else stats[a["entity_id"]]["clk"]) for a in active}
    results = prob_best(arms, min_trials=c.get("min_impressions", 1000))
    by_id = {a["entity_id"]: a for a in ads}
    losers = [r for r in results if r.enough_data and r.prob_best < c.get("lose_threshold", 0.05)
              and _age_days(by_id[r.entity_id], today) >= c.get("min_age_days", 5)]
    losers.sort(key=lambda r: r.prob_best)
    return {"ads": ads, "active": active, "pending": pending, "stats": stats, "objective": objective,
            "results": results, "by_id": by_id, "losers": losers,
            "metric": "노출당 전환" if objective == "conv_per_imp" else "CTR"}


def past_tests(cfg, db, gid: str, today: date) -> list[dict]:
    """지금까지 이 시스템이 넣은 소재의 실험 결과 (Claude 학습용).
    같은 기간 광고그룹 평균 클릭률과 비교해 '높음/낮음/판단 이름'을 붙인다."""
    out = []
    since = (today - timedelta(days=cfg.get("ads.creative.lookback_days", 14))).isoformat()
    group = [e for e in db.entities("ad", gid) if e["status"] in ("active", "paused")]
    tot_imp = sum(db.stats_window(e["entity_id"], since)["imp"] for e in group)
    tot_clk = sum(db.stats_window(e["entity_id"], since)["clk"] for e in group)
    avg = tot_clk / tot_imp if tot_imp else 0
    for p in db.proposals(["live"], gid):
        if (p["kind"] or "creative") != "creative" or not p["new_ad_id"]:
            continue
        s = db.stats_window(p["new_ad_id"], (p["decided_at"] or p["created_at"] or since)[:10])
        ctr = s["clk"] / s["imp"] if s["imp"] else 0
        # 그룹 평균 클릭률로 '클릭 5회'가 기대될 만큼 노출이 쌓여야 판단 (클릭이 드문 계정에서 성급한 판정 방지)
        need = max(cfg.get("ads.creative.min_impressions", 1000), int(5 / avg) if avg else 10**9)
        if s["imp"] < need:
            verdict = f"데이터 수집 중 (노출 {int(s['imp']):,} / 판단 기준 {need:,})"
        elif ctr >= avg * 1.2:
            verdict = f"그룹 평균보다 높음 (CTR {ctr:.2%} vs 평균 {avg:.2%})"
        elif ctr <= avg * 0.8:
            verdict = f"그룹 평균보다 낮음 (CTR {ctr:.2%} vs 평균 {avg:.2%})"
        else:
            verdict = f"평균 수준 (CTR {ctr:.2%})"
        out.append({"text": f"{p['headline']} / {p['description']}", "pattern": p["pattern"],
                    "hypothesis": p["hypothesis"], "result": verdict})
    for p in db.proposals(["rejected"], gid)[:5]:
        if (p["kind"] or "creative") == "creative":
            out.append({"text": f"{p['headline']} / {p['description']}", "pattern": p["pattern"],
                        "result": "사장님이 거절함 — 이 방향은 피하세요"})
    return out


def competitor_names(cfg, db) -> list[str]:
    names = list(cfg.get("inspiration.competitor_names", []) or [])
    area_words = {cfg.get("business.area", ""), cfg.get("business.short_name", "")}
    for kw in cfg.get("place_tracking.keywords", []) or []:
        hist = db.rank_history(kw, limit=1)
        if hist and hist[-1]["top_competitors"]:
            for n in json.loads(hist[-1]["top_competitors"]):
                names.append(n)
                head = n.split()[0] if n.split() else ""
                if len(head) >= 3 and head not in area_words:
                    names.append(head)
    own = cfg.get("business.name", "")
    return sorted({n for n in names if n and n != own and n not in own})


def propose(cfg, db, today: date | None = None) -> tuple[list[int], list[str]]:
    """새 승인 요청 id 목록과 메모 반환."""
    today = today or date.today()
    c = cfg.get("ads.creative", {}) or {}
    max_active = c.get("max_active_ads", 4)
    max_open = cfg.get("approvals.max_open_per_adgroup", 2)
    refs = [dict(r) for r in db.top_inspirations(cfg.get("inspiration.top_k", 6),
                                                  cfg.get("inspiration.per_source", 3))]
    banned_extra = competitor_names(cfg, db)
    new_ids: list[int] = []
    notes: list[str] = []
    if not refs:
        notes.append("업계 인기 콘텐츠가 없습니다 — `inspire` 실행 또는 소스 설정 확인. 템플릿으로 대체합니다.")

    for g in managed_adgroups(cfg):
        gid, gname = g["id"], g.get("name", g["id"])
        a = analyze_group(cfg, db, gid, today)
        types = {(json.loads(x["meta"] or "{}") or {}).get("type") for x in a["ads"]}
        if a["ads"] and not types & TEXT_AD_TYPES:
            notes.append(f"[{gname}] 문구 소재가 아닌 광고그룹({', '.join(t for t in types if t)})이라 건너뜀")
            continue
        open_props = [x for x in db.proposals(OPEN, gid) if (x["kind"] or "creative") == "creative"]
        targeted = {p["replaces_ad_id"] for p in open_props if p["replaces_ad_id"]}
        free_losers = [r for r in a["losers"] if r.entity_id not in targeted]
        open_adds = sum(1 for p in open_props if not p["replaces_ad_id"] and p["status"] in ("pending", "approved"))
        slots = max(max_active - len(a["active"]) - len(a["pending"]) - open_adds, 0)
        room = max(max_open - len(open_props), 0)
        n = min(len(free_losers) + slots, room)
        for x in a["ads"]:
            if x["status"] == "rejected":
                notes.append(f"[{gname}] 네이버 검수 반려 소재: {x['label']} — 광고관리에서 사유 확인")
        if n <= 0:
            if free_losers and not room:
                notes.append(f"[{gname}] 패자 소재가 있지만 승인 대기 중인 제안이 {len(open_props)}건 — 먼저 처리해 주세요")
            continue

        winners = [{"text": a["by_id"][r.entity_id]["label"].replace("|", " / "), a["metric"]: f"{r.rate:.2%}"}
                   for r in a["results"][:2] if r.prob_best >= 0.3]
        loser_info = [{"text": a["by_id"][r.entity_id]["label"].replace("|", " / "), a["metric"]: f"{r.rate:.2%}"}
                      for r in a["losers"]]
        existing = {tuple(x["label"].split("|", 1)) for x in a["ads"] if "|" in x["label"]}
        existing |= {(p["headline"], p["description"]) for p in db.proposals(adgroup_id=gid)}
        from . import photos as photo_lib
        from .reviewer import review
        cat = photo_lib.catalog(db)
        variants, rejected, patterns = copygen.generate(cfg, gname, winners, loser_info, existing, n,
                                                        refs, banned_extra, past_tests(cfg, db, gid, today), cat)
        notes += [f"[{gname}] 문구 탈락: {x}" for x in rejected]
        # 승인 요청 전 사전 점검 (생성 호출 안의 자체 점검 + 규칙 재검사, 사진 선택)
        by_photo = {p["id"]: p for p in cat}
        reviewed, review_notes = review(cfg, variants, cat,
                                        list(cfg.get("copygen.banned_words", [])) + banned_extra, existing)
        notes += [f"[{gname}] {x}" for x in review_notes]
        variants = [v for v, _ in reviewed]
        cards = [v.card for v in variants]
        reviews = [r for _, r in reviewed]

        for i, (v, rv) in enumerate(zip(variants, reviews)):
            loser = free_losers[i] if i < len(free_losers) else None
            if loser:
                lab = a["by_id"][loser.entity_id]["label"]
                reason = (f"패자 교체: {a['metric']} {loser.rate:.2%} (노출 {loser.imp:,}), "
                          f"최고일 확률 {loser.prob_best:.1%}")
            else:
                lab = None
                reason = f"빈 자리 추가 (활성 {len(a['active'])} + 검수대기 {len(a['pending'])} < {max_active})"
            pid = db.add_proposal(
                adgroup_id=gid, adgroup_name=gname, headline=v.headline, description=v.description,
                hypothesis=v.hypothesis, pattern=v.pattern, inspiration_ids=json.dumps(v.inspired_by),
                replaces_ad_id=loser.entity_id if loser else None, replaces_label=lab,
                reason=reason, source=v.source,
                review=json.dumps({k: rv.get(k) for k in ("verdict", "risk", "issues", "checked_by", "original")},
                                  ensure_ascii=False),
                photo=json.dumps({"path": by_photo[rv["photo_id"]]["path"], "reason": rv.get("photo_reason", ""),
                                  "description": by_photo[rv["photo_id"]]["description"]}, ensure_ascii=False)
                if rv.get("photo_id") in by_photo else None,
            )
            new_ids.append(pid)
            if not rv.get("photo_id") in by_photo and cfg.get("photos.generate", True):
                # 맞는 실제 사진이 없으면 그래픽 카드 이미지를 만든다 (가짜 매장 사진은 만들지 않음)
                from .imagegen import make_for_proposal
                try:
                    make_for_proposal(cfg, db, pid, list(cfg.get("copygen.banned_words", [])) + banned_extra,
                                      card=cards[i])
                except Exception as e:
                    notes.append(f"[{gname}] #{pid} 이미지 생성 실패: {str(e)[:100]}")
    return new_ids, notes


def drop_unmanaged(cfg, db) -> list[str]:
    """관리 대상에서 빠진 광고그룹(예: 파워컨텐츠)의 승인 대기 제안을 정리."""
    managed = {g["id"] for g in managed_adgroups(cfg)}
    out = []
    for p in db.proposals(["pending", "approved"]):
        ads = db.entities("ad", p["adgroup_id"])
        types = {(json.loads(x["meta"] or "{}") or {}).get("type") for x in ads}
        non_text = bool(ads) and not types & TEXT_AD_TYPES
        if p["adgroup_id"] not in managed or non_text:
            if db.transition(p["id"], p["status"], status="expired",
                             note="문구 소재를 넣을 수 없는 광고그룹(파워컨텐츠 등)이라 자동 제외"):
                out.append(f"#{p['id']} 자동 제외 ({p['adgroup_name']})")
    return out
