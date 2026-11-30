"""키워드 정리 제안 (승인 후에만 반영). 입찰가는 절대 바꾸지 않고, 키워드 ON/OFF 만 제안한다.

판단 기준 (config 의 keywords_policy 로 조정):
 1. 넓은 검색어: 최근 28일 노출이 많은데(기본 3,000회+) 클릭률이 아주 낮은(기본 0.1% 미만) 키워드
    → 우리 가게를 찾는 사람보다 관련 없는 사람에게 주로 보이고 있다는 신호.
    네이버 품질지수에는 클릭률이 반영되는 것으로 알려져 있어, 이런 키워드가 광고그룹 전체에 불리할 수 있다.
 2. 전환 없는 클릭: 전환추적이 켜져 있는 경우에만, 클릭이 꽤 있는데 전환 0인 키워드.
지역·브랜드 키워드(protect_contains)는 어떤 경우에도 제안하지 않는다.
"""
from __future__ import annotations

from datetime import date, timedelta

from .sync import managed_adgroups


def _won(n: float) -> str:
    return f"{int(round(n)):,}원"


def keyword_proposals(cfg, db, today: date | None = None) -> tuple[list[int], list[str]]:
    kp = cfg.get("keywords_policy", {}) or {}
    if not kp.get("enabled", True):
        return [], []
    today = today or date.today()
    lookback = kp.get("lookback_days", 28)
    since = (today - timedelta(days=lookback)).isoformat()
    protect = [w.lower() for w in kp.get("protect_contains", [])]
    week_ago = (today - timedelta(days=7)).isoformat()
    made_this_week = sum(1 for p in db.proposals(limit=500)
                         if (p["kind"] or "") == "keyword_pause" and (p["created_at"] or "") >= week_ago)
    max_new = max(kp.get("max_new_per_week", 3) - made_this_week, 0)   # 지난 7일 동안 낸 제안까지 포함해서 셈
    floor = kp.get("min_active_keywords", 10)
    open_kw = [p for p in db.proposals(["pending", "approved"]) if (p["kind"] or "") == "keyword_pause"]
    room = max(kp.get("max_open", 3) - len(open_kw), 0)
    targeted = {p["target_id"] for p in open_kw}
    rejected_before = {p["target_id"] for p in db.proposals(["rejected", "expired"])
                       if (p["kind"] or "") == "keyword_pause"}
    ids: list[int] = []
    notes: list[str] = []
    for g in managed_adgroups(cfg):
        if room <= 0:
            break
        kws = [k for k in db.entities("keyword", g["id"]) if k["status"] == "active"]
        stats = {k["entity_id"]: db.stats_window(k["entity_id"], since) for k in kws}
        group_conv = sum(s["conv"] for s in stats.values())
        group_clk = sum(s["clk"] for s in stats.values())
        cands = []
        for k in kws:
            label = (k["label"] or "").lower()
            if any(w in label for w in protect) or k["entity_id"] in targeted or k["entity_id"] in rejected_before:
                continue
            s = stats[k["entity_id"]]
            imp, clk, cost, conv = int(s["imp"]), int(s["clk"]), s["cost"], s["conv"]
            ctr = clk / imp if imp else 0
            if imp >= kp.get("broad_min_impressions", 3000) and ctr < kp.get("broad_max_ctr", 0.001):
                reason = (f"최근 {lookback}일 노출 {imp:,}회에 클릭 {clk}회 (클릭률 {ctr:.2%}). "
                          "넓은 검색어라 하양에서 헬스장·PT를 찾는 사람보다 관련 없는 사람에게 주로 보이는 것으로 보입니다.")
            elif group_conv > 0 and clk >= kp.get("noconv_min_clicks", 15) and conv == 0:
                reason = f"최근 {lookback}일 클릭 {clk}회·광고비 {_won(cost)} 동안 전환 0건."
            else:
                continue
            share = clk / group_clk if group_clk else 0
            if share >= kp.get("warn_click_share", 0.3):
                reason += (f"\n\n⚠️ **다만 최근 {lookback}일 광고그룹 클릭의 {share:.0%}가 이 키워드에서 나왔습니다.** "
                           "끄면 전체 클릭이 크게 줄 수 있으니, 클릭이 실제 문의로 이어졌는지 생각해 보고 결정해 주세요.")
            cands.append((imp, k, s, reason))
        cands.sort(key=lambda x: -x[0])
        can_pause = max(len(kws) - floor, 0)
        for imp, k, s, reason in cands[:min(room, max_new - len(ids), can_pause)]:
            impact = (f"최근 {lookback}일 기준으로 노출 -{int(s['imp']):,}회 · 클릭 -{int(s['clk'])}회 · "
                      f"광고비 -{_won(s['cost'])} 정도가 줄어듭니다 (입찰가는 그대로)")
            pid = db.add_proposal(
                kind="keyword_pause", target_id=k["entity_id"], adgroup_id=g["id"],
                adgroup_name=g.get("name", g["id"]), headline=k["label"], description="키워드 끄기",
                hypothesis="관련 없는 노출을 줄여 광고그룹 클릭률(품질)을 올리고 엉뚱한 클릭을 막을 수 있는지",
                pattern=impact, reason=reason, source="rule",
            )
            ids.append(pid)
            room -= 1
        if len(cands) > len(ids):
            notes.append(f"[{g.get('name')}] 정리 후보 키워드가 더 있지만 한 주에 {kp.get('max_new_per_week', 3)}개까지만 제안합니다")
    return ids, notes
