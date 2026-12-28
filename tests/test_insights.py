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


def test_danmaku_peaks_and_unique_senders():
    work = {"title": "t", "duration_s": 60, "published_at": "2025-01-01T00:00:00"}
    danmaku = [{"offset_ms": (i % 6) * 10_000 + 500, "content": "高能" if i % 6 == 0 else "哈哈哈", "sender_hash": f"h{i % 4}"}
               for i in range(60)]
    out = compute_insights(work, [], danmaku, [])
    assert out["audience"]["unique_senders"] == 4
    assert out["danmaku_energy"]["peaks"], "应至少检测到一个高能窗口"
    peak = out["danmaku_energy"]["peaks"][0]
    assert peak["count"] == max(10, 10) or peak["count"] >= 10
