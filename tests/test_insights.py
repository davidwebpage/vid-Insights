from vid_insights.pipeline.insights import compute_insights


def _c(cid, content, like=0, reply=0, raw=None, date=None):
    return {"comment_id": cid, "author_name": f"u{cid}", "content": content, "like_count": like,
            "reply_count": reply, "raw": raw or {}, "published_at": date}


def test_engagement_rates_and_content_guess():
    work = {"title": "t", "duration_s": 100, "published_at": "2025-01-01T00:00:00"}
    snaps = [{"date": "2025-06-01", "play": 10000, "like": 500, "coin": 100, "favorite": 600,
              "share": 10, "reply": 50, "danmaku": 80}]
    out = compute_insights(work, [], [], snaps)
    e = out["engagement"]
    assert e["like_rate"] == 5.0
    assert e["coin_rate"] == 1.0
    # 收藏/点赞 = 1.2 > 0.5 → 工具向
    assert "工具向" in e["content_type_guess"]


def test_question_and_location_and_lv():
    work = {"title": "t", "duration_s": 100, "published_at": "2025-01-01T00:00:00"}
    comments = [
        _c("1", "这个怎么用啊？", like=10, raw={"member": {"level_info": {"current_level": 5}}, "reply_control": {"location": "IP属地：上海"}}),
        _c("2", "为什么是这样的", like=5, raw={"member": {"level_info": {"current_level": 2}}, "reply_control": {"location": "IP属地：广东"}}),
        _c("3", "太棒了", like=1, raw={}),
    ]
    out = compute_insights(work, comments, [], [])
    assert out["text"]["question_ratio"] == round(2 / 3 * 100, 2)
    assert {"lv": 5, "count": 1} in out["audience"]["lv_dist"]
    assert out["audience"]["locations"][0]["name"] in ("上海", "广东")


def test_audience_profile_vs_baseline():
    """跨作品画像：显著差异要出结论，无差异不硬凑。"""
    work = {"title": "t", "duration_s": 100, "published_at": "2025-01-01T00:00:00"}
    # 当前作品：高等级浓度极高（4/5 是 Lv6）
    cur = [
        _c("1", "好", raw={"member": {"level_info": {"current_level": 6}}}),
        _c("2", "好", raw={"member": {"level_info": {"current_level": 6}}}),
        _c("3", "好", raw={"member": {"level_info": {"current_level": 6}}}),
        _c("4", "好", raw={"member": {"level_info": {"current_level": 6}}}),
        _c("5", "好", raw={"member": {"level_info": {"current_level": 2}}}),
    ]
    # 其他两个作品：高等级占比都很低
    others_aud = []
    for i in range(2):
        cs = [
            _c("a", "嗯", raw={"member": {"level_info": {"current_level": 6}}}),
            _c("b", "嗯", raw={"member": {"level_info": {"current_level": 1}}}),
            _c("c", "嗯", raw={"member": {"level_info": {"current_level": 1}}}),
        ]
        others_aud.append(compute_insights(work, cs, [], [])["audience"])
    baseline = __import__("vid_insights.pipeline.insights", fromlist=["build_audience_baseline"]).build_audience_baseline(others_aud)
    assert baseline and baseline["work_count"] == 2
    out = compute_insights(work, cur, [], [], baseline=baseline)
    findings = out["audience"]["profile"]["findings"]
    assert any("高等级" in f["text"] and "高" in f["text"] for f in findings), f"应识别高等级显著偏高: {findings}"
    # 无基线（库里只有 1 个视频）→ 不出对比结论
    out2 = compute_insights(work, cur, [], [], baseline=None)
    assert out2["audience"]["profile"]["findings"] == []


def test_fans_medal_and_decor():
    """粉丝牌口径：fans_detail 佩戴即本 UP 真实粉丝；装扮计数独立。"""
    work = {"title": "t", "duration_s": 100, "published_at": "2025-01-01T00:00:00"}
    comments = [
        _c("1", "好", raw={"member": {"fans_detail": {"medal_name": "飓风", "level": 12}, "pendant": {"name": "格兰芬多"}, "nameplate": {"name": "x"}, "is_senior_member": 1}}),
        _c("2", "好", raw={"member": {"fans_detail": {"medal_name": "飓风", "level": 5}}}),
        _c("3", "好", raw={}),
    ]
    aud = compute_insights(work, comments, [], [])["audience"]
    m = aud["medal"]
    assert m["available"] and m["seen"] == 2 and m["medal_name"] == "飓风"
    assert m["core_fans"] == 1  # 只有 1 人 ≥10 级
    assert m["fan_ratio"] == 100.0  # 两个有 member 的观众都佩戴
    d = aud["decor"]
    assert d["pendant_count"] == 1 and d["nameplate_count"] == 1 and d["senior_count"] == 1
    # 无牌子 → available False，不炸
    aud2 = compute_insights(work, [_c("4", "嗯", raw={})], [], [])["audience"]
    assert not aud2["medal"]["available"]


def test_danmaku_peaks_and_unique_senders():
    work = {"title": "t", "duration_s": 60, "published_at": "2025-01-01T00:00:00"}
    danmaku = [{"offset_ms": (i % 6) * 10_000 + 500, "content": "高能" if i % 6 == 0 else "哈哈哈", "sender_hash": f"h{i % 4}"}
               for i in range(60)]
    out = compute_insights(work, [], danmaku, [])
    assert out["audience"]["unique_senders"] == 4
    assert out["danmaku_energy"]["peaks"], "应至少检测到一个高能窗口"
    peak = out["danmaku_energy"]["peaks"][0]
    assert peak["count"] == max(10, 10) or peak["count"] >= 10
