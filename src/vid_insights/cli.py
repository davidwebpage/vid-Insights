"""命令行入口：vid-insights ingest / report / serve / runs（发行名 vid-insights，Python 包名 vid_insights）"""

from __future__ import annotations

import argparse
import json
import sys


def main() -> None:
    parser = argparse.ArgumentParser(
        prog="vid-insights",
        description="Vid Insights · 视频洞察 Agent（同时是一套可拆解的 Agent 设计参考实现）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_ing = sub.add_parser("ingest", help="采集一个 B 站视频：信息/评论/弹幕 → 落库")
    p_ing.add_argument("bvid", help="BV 号或视频链接")
    p_ing.add_argument("--max-comments", type=int, default=1000)
    p_ing.add_argument("--max-danmaku", type=int, default=500)
    p_ing.add_argument("--reply-scope", type=int, default=20, help="抓取楼中楼的主评论数（按点赞取前 N）")
    p_ing.add_argument("--max-replies-per-comment", type=int, default=20, help="每条主评论最多抓取的楼中楼条数")

    p_rep = sub.add_parser("report", help="对已入库视频生成分析报告（MD + HTML）")
    p_rep.add_argument("bvid", help="BV 号或视频链接")
    p_rep.add_argument("--llm", action="store_true", help="用 LLM 归纳主题（需在 .env 配置）")

    p_serve = sub.add_parser("serve", help="启动 Web 看板 + API")
    p_serve.add_argument("--host", default="127.0.0.1")
    p_serve.add_argument("--port", type=int, default=8000)

    p_runs = sub.add_parser("runs", help="查看最近执行记录")
    p_runs.add_argument("--limit", type=int, default=10)

    p_prune = sub.add_parser("prune", help="清理过期 Trace 与报告文件（保留最近 N 份，防止磁盘无限增长）")
    p_prune.add_argument("--keep-traces", type=int, default=150)
    p_prune.add_argument("--keep-reports", type=int, default=60)
    p_prune.add_argument("--dry-run", action="store_true", help="只打印将删除的文件，不真正删除")

    p_doctor = sub.add_parser("doctor", help="自检：配置、数据库、依赖、数据目录是否就绪")

    p_ask = sub.add_parser("ask", help="Agent 会话：用自然语言问库内数据（LLM 多轮工具调用）")
    p_ask.add_argument("question", help="你的问题，用引号包起来")
    p_ask.add_argument("--model", default=None, help="模型（默认用 .env 里的 VID_INSIGHTS_LLM_MODEL）")

    args = parser.parse_args()

    if args.command == "ingest":
        from .adapters.bilibili import extract_bvid
        from .pipeline.ingest import ingest_bilibili

        summary = ingest_bilibili(
            extract_bvid(args.bvid), args.max_comments, args.max_danmaku, args.reply_scope, args.max_replies_per_comment
        )
        print(f"✅ 采集完成：{summary['title']}")
        cov = summary.get("comment_coverage") or {}
        print(f"   评论 {summary['comments_fetched']} 条 + 楼中楼 {summary['replies_fetched']} 条（新增 {summary['comments_new']}）/ 弹幕 {summary['danmaku_fetched']} 条")
        if cov.get("capped"):
            print(f"   ⚠️ 评论覆盖率不足：仅取到 {cov['fetched']} 条 / 全站 {cov['server_total']} 条（{cov.get('coverage_ratio')}%）。{cov.get('note', '')}")
        elif cov.get("coverage") == "target_reached":
            print(f"   ℹ️ 已按评论上限 {cov['requested']} 采集（全站 {cov['server_total']} 条），调大 --max-comments 可继续采集")
        print(f"   run_id: {summary['run_id']}")
    elif args.command == "report":
        from .adapters.bilibili import extract_bvid
        from .db import session_scope
        from .models import Work
        from .pipeline.report import generate_report
        from sqlalchemy import select

        bvid = extract_bvid(args.bvid)
        with session_scope() as session:
            work = session.execute(select(Work).where(Work.platform == "bilibili", Work.work_id == bvid)).scalar_one_or_none()
            if work is None:
                print(f"❌ {bvid} 还未采集，请先执行：vid-insights ingest {bvid}")
                sys.exit(1)
            work_pk = work.id
        result = generate_report(work_pk, use_llm=args.llm)
        print(f"✅ 报告已生成（{len(result['themes'])} 个主题）")
        print(f"   Markdown: {result['md_path']}")
        print(f"   HTML:     {result['html_path']}")
        print(f"   run_id:   {result['run_id']}")
        print()
        print(result["markdown"])
    elif args.command == "ask":
        from .pipeline.agent import ask as run_agent

        out = run_agent(args.question, model=args.model)
        print(f"🤖 Agent 回答（{out['rounds']} 轮 · {len(out['tool_calls'])} 次工具调用 · Token {out['tokens_in']}入/{out['tokens_out']}出）")
        print(f"   run_id: {out['run_id']}")
        for tc in out["tool_calls"]:
            print(f"   🔧 {tc['tool']}({json.dumps(tc['arguments'], ensure_ascii=False)}) → {tc['status']}")
        print()
        print(out["answer"])
    elif args.command == "serve":
        import uvicorn

        print(f"Vid Insights 看板：http://{args.host}:{args.port}")
        uvicorn.run("vid_insights.api.main:app", host=args.host, port=args.port)
    elif args.command == "runs":
        from .db import init_db, session_scope
        from .models import AgentRun
        from sqlalchemy import select

        init_db()
        with session_scope() as session:
            runs = session.execute(select(AgentRun).order_by(AgentRun.id.desc()).limit(args.limit)).scalars().all()
            if not runs:
                print("（还没有执行记录）")
            for r in runs:
                print(f"{r.run_id}  {r.kind:<7} {r.status:<7} {r.note[:60]}")
    elif args.command == "prune":
        from .db import init_db

        init_db()
        settings = __import__("vid_insights.settings", fromlist=["get_settings"]).get_settings()
        data_dir = settings.data_dir
        removed = 0

        def _prune_dir(folder, suffixes, keep):
            nonlocal removed
            files = sorted(
                [p for p in folder.glob("*") if p.suffix in suffixes and p.is_file()],
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            for p in files[keep:]:
                print(("would remove " if args.dry_run else "remove ") + str(p))
                if not args.dry_run:
                    p.unlink(missing_ok=True)
                removed += 1

        traces = data_dir / "traces"
        if traces.exists():
            _prune_dir(traces, {".jsonl"}, args.keep_traces)
        reports = data_dir / "reports"
        if reports.exists():
            _prune_dir(reports, {".md", ".html"}, args.keep_reports * 2)
        print(f"{'将' if args.dry_run else '已'}清理 {removed} 个文件")
    elif args.command == "doctor":
        from .db import init_db, session_scope
        from .settings import get_settings
        from sqlalchemy import text

        s = get_settings()
        print(f"数据目录   : {s.data_dir}（{'可写' if __import__('os').access(s.data_dir, 2) else '不可写'}）")
        print(f"数据库     : {s.db_url}")
        try:
            init_db()
            with session_scope() as session:
                works = session.execute(text("SELECT COUNT(*) FROM works")).scalar()
                reports_n = session.execute(text("SELECT COUNT(*) FROM analysis_reports")).scalar()
            print(f"数据库连接 : OK（作品 {works} · 报告 {reports_n}）")
        except Exception as exc:  # pragma: no cover
            print(f"数据库连接 : 失败 {exc}")
        print(f"LLM 配置   : {'已配置 ' + s.llm_model if s.llm_api_key and s.llm_base_url else '未配置（报告将走规则版）'}")
        try:
            import segno  # noqa: F401

            print("segno      : OK（扫码登录可用）")
        except Exception:
            print("segno      : 缺失（扫码登录不可用，pip install segno）")


if __name__ == "__main__":
    main()
