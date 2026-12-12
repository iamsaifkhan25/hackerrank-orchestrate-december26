"""Campaign budget agent: generate output.csv for every request.

Usage (from the repository root):
    python code/main.py                       # full run, writes ./output.csv (run from the repo root)
    python code/main.py --cases case_36,case_37 --output /tmp/out.csv
    python code/main.py --no-llm              # deterministic plan only, template text
    python code/main.py --fresh               # ignore cached model answers (real token spend)
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from agent.agent import CaseAgent  # noqa: E402
from agent.data import DataStore, read_requests  # noqa: E402
from agent.llm import LEDGER, OpenAIClient  # noqa: E402
from agent.usage import write_usage_report  # noqa: E402

COLUMNS = ["case_id", "allocations_json", "unallocated_budget_usd", "decision_metrics_json",
           "creative_recommendations_json", "comparisons_json", "evidence_refs_json", "rationale"]


def write_csv(rows: list[dict], path: Path) -> None:
    with open(path, "w", encoding="utf-8", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=COLUMNS, lineterminator="\n", quoting=csv.QUOTE_MINIMAL)
        w.writeheader()
        for r in rows:
            w.writerow({k: r[k] for k in COLUMNS})


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--input", default=None, help="requests CSV (default: dataset/marketing_requests.csv)")
    ap.add_argument("--dataset", default=None, help="dataset folder (default: ORCHESTRATE_DATASET or ../dataset)")
    ap.add_argument("--output", default="output.csv", help="output CSV (default: ./output.csv)")
    ap.add_argument("--cases", default=None, help="comma-separated case IDs to run")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--no-llm", action="store_true", help="skip model calls (deterministic plan, template text)")
    ap.add_argument("--fresh", action="store_true", help="ignore cached model responses")
    ap.add_argument("--traces", default=str(HERE / "traces"), help="directory for per-case traces")
    ap.add_argument("--usage-report", default=str(HERE / "evaluation" / "usage_report.md"))
    args = ap.parse_args()

    ds = DataStore(Path(args.dataset)) if args.dataset else DataStore()
    req_path = Path(args.input) if args.input else ds.root / "marketing_requests.csv"
    cases = read_requests(req_path)
    if args.cases:
        wanted = set(args.cases.split(","))
        cases = [c for c in cases if c["case_id"] in wanted]
    client = None if args.no_llm else OpenAIClient(cache_mode="refresh" if args.fresh else "use")
    if client is not None and not client.available:
        print("OPENAI_API_KEY not set: running deterministic plan with template text.", file=sys.stderr)
    agent = CaseAgent(ds, client, use_llm=not args.no_llm)
    trace_dir = Path(args.traces)
    trace_dir.mkdir(parents=True, exist_ok=True)

    t0 = time.time()
    results: dict[str, dict] = {}
    failures: dict[str, str] = {}
    fallbacks: list[str] = []
    with ThreadPoolExecutor(max_workers=max(1, args.workers)) as pool:
        futs = {pool.submit(agent.run, c): c["case_id"] for c in cases}
        for i, fut in enumerate(as_completed(futs), 1):
            cid = futs[fut]
            try:
                row, trace = fut.result()
                results[cid] = row
                if "narrative_fallback" in trace["steps"]:
                    fallbacks.append(cid)
                (trace_dir / f"{cid}.json").write_text(json.dumps(trace, ensure_ascii=False, indent=1, default=str),
                                                        encoding="utf-8")
            except Exception as exc:  # report and continue; the run summary lists failures
                failures[cid] = f"{type(exc).__name__}: {exc}"
            if i % 25 == 0 or i == len(cases):
                print(f"[{i}/{len(cases)}] {time.time() - t0:.0f}s elapsed, {len(failures)} failures", file=sys.stderr)

    rows = [results[c["case_id"]] for c in cases if c["case_id"] in results]
    write_csv(rows, Path(args.output))
    elapsed = time.time() - t0
    run_meta = {"requests": len(cases), "written": len(rows), "failures": failures, "elapsed_s": round(elapsed, 1),
                "input": str(req_path.name), "output": str(Path(args.output).name), "fresh": args.fresh,
                "llm": not args.no_llm, "narrative_fallbacks": sorted(fallbacks, key=lambda c: int(c.split("_")[-1])),
                "failed_model_requests": LEDGER.failures}
    (trace_dir / "_run.json").write_text(json.dumps(run_meta, indent=1), encoding="utf-8")
    LEDGER.dump(trace_dir / "_usage.jsonl")
    if not args.no_llm and not args.cases and args.input is None:  # the scored full run only
        write_usage_report(LEDGER.records, len(cases), Path(args.usage_report), run_meta)
    print(f"Wrote {len(rows)} rows to {args.output} in {elapsed:.0f}s; {len(failures)} failures.", file=sys.stderr)
    for cid, err in failures.items():
        print(f"  {cid}: {err}", file=sys.stderr)
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
