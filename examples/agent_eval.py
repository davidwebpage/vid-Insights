#!/usr/bin/env python3
"""真实模型 Agent 评测（golden set）：固定问题 + 期望行为 → 通过率 / 轮数 / token 基线。

与 tests/ 里「注入假模型」的机制单测互补：单测证明循环会转，这套评测看真模型答得对不对。
默认把 SQLite 库复制到临时目录再跑（不会写生产库、不污染生产 Trace、不写生产记忆）；
要直接在原数据目录上跑，显式加 --no-copy。

用法：
    .venv/bin/python examples/agent_eval.py --list
    .venv/bin/python examples/agent_eval.py                     # 全套（真实模型，会花钱/耗时）
    .venv/bin/python examples/agent_eval.py --case stats_bv     # 只跑一条
    .venv/bin/python examples/agent_eval.py --out var/eval/run.json

退出码：全部 case 通过 = 0；有失败 = 1（适合接 CI 的「真模型冒烟」）。
评测会调用真实 LLM（.env 里的 VID_INSIGHTS_LLM_*），并受 llm_min_interval 限速；
不是离线测试，不要放进默认 pytest。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
GOLDEN = Path(__file__).resolve().with_name("agent_golden.json")
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))


def load_golden(path: Path = GOLDEN) -> tuple[dict, list[dict]]:
    doc = json.loads(path.read_text(encoding="utf-8"))
    cases = doc["cases"]
    ids = [c["id"] for c in cases]
    if len(ids) != len(set(ids)):
        raise ValueError("golden case id 重复")
    return doc, cases


def isolate_data_dir() -> Path:
    """把 SQLite 库复制到临时目录并切过去：评测会写 trace / 报告 / 记忆，不能污染生产数据。"""
    from vid_insights import db as db_mod
    from vid_insights.settings import get_settings

    settings = get_settings()
    url = settings.db_url
    if not url.startswith("sqlite"):
        raise SystemExit("当前数据源不是 SQLite，无法自动隔离；请显式加 --no-copy 在原库上跑")
    db_path = Path(url.split("///", 1)[1])
    if not db_path.is_absolute():
        db_path = (ROOT / db_path).resolve()
    if not db_path.exists():
        raise SystemExit(f"找不到数据库 {db_path}（先用 vid-insights 采集数据）")
    tmp = Path(tempfile.mkdtemp(prefix="vid_insights-eval-"))
    shutil.copy2(db_path, tmp / "vid_insights.db")
    os.environ["VID_INSIGHTS_DATA_DIR"] = str(tmp)
    os.environ["VID_INSIGHTS_DB_URL"] = f"sqlite:///{tmp / 'vid_insights.db'}"
    get_settings.cache_clear()
    db_mod.engine = None
    db_mod.SessionLocal = None
    db_mod.init_db()
    return tmp


def evaluate(case: dict, out: dict, error: str | None = None) -> list[dict]:
    """按 case["expect"] 逐项检查一次真实运行的结果，返回 checks 列表。"""
    checks: list[dict] = []
    exp = case.get("expect") or {}

    def add(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"check": name, "ok": bool(ok), "detail": detail[:300]})

    if error:
        add("run", False, error)
        return checks

    answer = out.get("answer") or ""
    skills = [s.get("name") for s in out.get("skills") or []]
    called = [t.get("tool") for t in out.get("tool_calls") or []]
    ok_tools = [t.get("tool") for t in out.get("tool_calls") or [] if t.get("status") == "ok"]
    ver = out.get("verification") or {}
    vstatus = ver.get("status")

    if "skills_any" in exp:
        want = list(exp["skills_any"])
        add("skills_any", any(s in skills for s in want), f"skills={skills} want_any={want}")
    if "tools_any" in exp:
        want = list(exp["tools_any"])
        add("tools_any", any(t in ok_tools for t in want), f"ok_tools={ok_tools} want_any={want}")
    if "tools_all" in exp:
        want = list(exp["tools_all"])
        add("tools_all", all(t in ok_tools for t in want), f"ok_tools={ok_tools} want_all={want}")
    if exp.get("no_tools"):
        add("no_tools", not called, f"tool_calls={called}")
    if "max_rounds" in exp:
        add("max_rounds", int(out.get("rounds") or 0) <= int(exp["max_rounds"]),
            f"rounds={out.get('rounds')} <= {exp['max_rounds']}")
    if "answer_any" in exp:
        low = answer.lower()
        add("answer_any", any(str(s).lower() in low for s in exp["answer_any"]), f"want_any={exp['answer_any']}")
    if "answer_regex_any" in exp:
        add("answer_regex_any", any(re.search(p, answer, re.I) for p in exp["answer_regex_any"]),
            " | ".join(exp["answer_regex_any"]))
    if "answer_regex_all" in exp:
        add("answer_regex_all", all(re.search(p, answer, re.I) for p in exp["answer_regex_all"]),
            " | ".join(exp["answer_regex_all"]))
    if "answer_min_chars" in exp:
        add("answer_min_chars", len(answer) >= int(exp["answer_min_chars"]), f"chars={len(answer)}")
    if "min_memories_saved" in exp:
        n = len(out.get("memories_saved") or [])
        add("min_memories_saved", n >= int(exp["min_memories_saved"]), f"saved={n}")
    # 回答核验是新增的验证层：默认要求不能是「未通过」（skipped 视为可接受：无数字可核）
    if not exp.get("allow_verify_failed"):
        add("verify_not_failed", vstatus != "failed", f"verify={vstatus} issues={ver.get('issues')}")
    return checks


def _fmt_row(cells: list[str], widths: list[int]) -> str:
    return "  ".join(c.ljust(w) for c, w in zip(cells, widths))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Vid Insights Agent golden-set 真实模型评测")
    ap.add_argument("--list", action="store_true", help="只列出 golden cases，不调用模型")
    ap.add_argument("--case", action="append", dest="cases", metavar="ID", help="只跑指定 id（可重复）")
    ap.add_argument("--out", default=None, help="结果 JSON 输出路径（默认 var/eval/agent_eval_<时间>.json）")
    ap.add_argument("--no-copy", action="store_true", help="不复制数据目录，直接在配置的数据目录上跑")
    ap.add_argument("--max-rounds", type=int, default=None, help="覆盖单次提问的轮次上限")
    args = ap.parse_args(argv)

    doc, cases = load_golden()
    if args.cases:
        by_id = {c["id"]: c for c in cases}
        missing = [x for x in args.cases if x not in by_id]
        if missing:
            ap.error(f"未知 case：{missing}；可选：{list(by_id)}")
        cases = [by_id[x] for x in args.cases]

    if args.list:
        print(f"golden set v{doc.get('version')} · 数据快照 {doc.get('data_snapshot', '')}")
        for c in cases:
            exp = ", ".join(sorted((c.get("expect") or {}).keys()))
            print(f"- {c['id']:<22} {c['question']}")
            print(f"  {'':<22} checks: {exp}")
        return 0

    from vid_insights.settings import get_settings

    settings = get_settings()
    if not (settings.llm_api_key and settings.llm_base_url and settings.llm_model):
        print("未配置 LLM（.env 的 VID_INSIGHTS_LLM_* 三项）；先用 --list 看题，配置后再跑真实评测。", file=sys.stderr)
        return 2

    tmp_dir = None if args.no_copy else isolate_data_dir()
    settings = get_settings()

    from vid_insights.pipeline.agent import ask

    t_start = time.monotonic()
    results: list[dict] = []
    for i, c in enumerate(cases, 1):
        print(f"[{i}/{len(cases)}] {c['id']} … ", end="", flush=True)
        t0 = time.monotonic()
        out: dict = {}
        error = None
        try:
            out = ask(c["question"], work_pk=c.get("work_pk"), max_rounds=args.max_rounds)
        except Exception as exc:  # 单条失败不打断整轮评测
            error = f"{type(exc).__name__}: {exc}"
        checks = evaluate(c, out, error)
        passed = all(x["ok"] for x in checks)
        rec = {
            "id": c["id"],
            "question": c["question"],
            "passed": passed,
            "failed_checks": [x["check"] for x in checks if not x["ok"]],
            "checks": checks,
            "rounds": out.get("rounds"),
            "tokens_in": out.get("tokens_in"),
            "tokens_out": out.get("tokens_out"),
            "verify_status": (out.get("verification") or {}).get("status"),
            "verify_issues": (out.get("verification") or {}).get("issues") or [],
            "skills": [s.get("name") for s in out.get("skills") or []],
            "tools": [f"{t.get('tool')}:{t.get('status')}" for t in out.get("tool_calls") or []],
            "duration_s": round(time.monotonic() - t0, 1),
            "answer": out.get("answer", ""),
            "error": error,
        }
        results.append(rec)
        print(("PASS" if passed else "FAIL") + f"  {rec['duration_s']}s  rounds={rec['rounds']}  "
              + ("; ".join(rec["failed_checks"]) if not passed else ""))

    total = len(results)
    passed_n = sum(1 for r in results if r["passed"])
    ran = [r for r in results if not r["error"]]
    summary = {
        "total": total,
        "passed": passed_n,
        "pass_rate": round(passed_n / total * 100, 1) if total else 0.0,
        "avg_rounds": round(sum((r["rounds"] or 0) for r in ran) / len(ran), 2) if ran else None,
        "avg_tokens": round(sum((r["tokens_in"] or 0) + (r["tokens_out"] or 0) for r in ran) / len(ran), 1) if ran else None,
        "verify_failed": sum(1 for r in ran if r["verify_status"] == "failed"),
        "total_seconds": round(time.monotonic() - t_start, 1),
    }

    out_path = Path(args.out) if args.out else ROOT / "var" / "eval" / f"agent_eval_{datetime.now():%Y%m%d-%H%M%S}.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    report = {
        "started": datetime.now().isoformat(timespec="seconds"),
        "golden_file": str(GOLDEN),
        "golden_version": doc.get("version"),
        "model": settings.llm_model,
        "base_url": settings.llm_base_url,
        "isolated_data_dir": str(tmp_dir) if tmp_dir else None,
        "summary": summary,
        "cases": results,
    }
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

    print("\n" + "=" * 62)
    print(f"通过 {passed_n}/{total}（{summary['pass_rate']}%）· 平均轮数 {summary['avg_rounds']} · "
          f"平均 tokens {summary['avg_tokens']} · 校验未通过 {summary['verify_failed']} · 用时 {summary['total_seconds']}s")
    print(f"模型 {settings.llm_model} · 结果 JSON：{out_path}")
    if tmp_dir:
        print(f"（隔离数据副本：{tmp_dir}）")
    return 0 if passed_n == total else 1


if __name__ == "__main__":
    sys.exit(main())
