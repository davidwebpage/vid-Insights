from vid_insights.pipeline.cluster import heuristic_themes


def _c(cid, content, like=0, sentiment=0, weight=1):
    return {"comment_id": cid, "author_name": f"u{cid}", "content": content,
            "like_count": like, "sentiment": sentiment, "weight": weight}


def test_heuristic_themes_buckets_and_citations():
    cleaned = [
        _c("1", "内容很干货，讲得清晰", like=10),
        _c("2", "干货不错，学到了", like=5),
        _c("3", "画质清晰，制作精良", like=8),
        _c("4", "画质也不错", like=2),
        _c("5", "建议下次加点案例", like=3),
        _c("6", "希望多讲讲原理", like=1),
    ]
    themes = heuristic_themes(cleaned)
    titles = [t["title"] for t in themes]
    assert "内容与信息量" in titles
    assert "画质与制作" in themes[titles.index("画质与制作")]["title"]
    # 每个主题的代表评论必须是输入里真实存在的 comment_id
    valid = {"1", "2", "3", "4", "5", "6"}
    for t in themes:
        for c in t["comments"]:
            assert c["comment_id"] in valid
    # 按声量排序，第一个主题权重最高
    assert themes[0]["weight"] >= themes[-1]["weight"]
