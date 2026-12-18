"""
evaluate.py — 期末報告用的實驗

實驗 A：正確性（同一組題目，三種做法）
  llm_only   直接問 LLM（不給任何資料）           → 基準線：數字能不能被驗證？
  wiki_raw   給 Wiki 證據，但不做檢查與修正       → 只靠「給資料」夠不夠？（= 第 1 輪輸出）
  wiki_loop  給 Wiki 證據 + 檢查 ↺ 修正 + 最後防線  → 本專案的做法
  指標：數字可溯源率、引文逐字通過率、預期數字命中率、缺口題是否正確說「沒有資料」、買賣建議次數

實驗 B：個人化（同一題產生新手版 / 進階版，打亂順序後匯出 CSV，請同學盲評）
"""
from __future__ import annotations

import csv
import json
import random
import re
import time
from pathlib import Path
from typing import Dict, List

import wiki_lint as WL

from .verify import ADVICE_RE, check_text, load_registry

ROOT = WL.ROOT


def _nums(text: str) -> set:
    return {m.group(0).replace(",", "") for m in WL.NUM_RE.finditer(WL.EVID_RE.sub(" ", text))}


def score(text: str, item: Dict, registry: Dict, gap_flag: bool = False) -> Dict:
    issues, st = check_text(text, registry)
    exp = item.get("expect", [])
    found = _nums(text)
    said_no = gap_flag or bool(re.search(r"沒有(足夠的)?資料|沒有這部分|還沒有|無法回答|不知道", text))
    return {
        "numbers": st["numbers"], "numbers_traced": st["numbers_ok"],
        "quotes": st["quotes"], "quotes_ok": st["quotes_ok"],
        "issues": len(issues), "advice": int(bool(ADVICE_RE.search(text))),
        "expect_hit": (sum(e in found for e in exp) / len(exp)) if exp else None,
        "gap_ok": int(said_no) if item["type"] == "gap" else None,
    }


def run_accuracy(assistant, questions_path: str = "eval/questions.json", label: str = "", out_dir: str = "eval") -> Dict:
    items = json.loads(Path(ROOT / questions_path).read_text(encoding="utf-8"))
    reg = load_registry()
    rows: List[Dict] = []
    for it in items:
        # llm_only
        t = assistant.llm.complete(f"請用繁體中文回答這個關於美股公司財報的問題，盡量給具體數字：{it['q']}",
                                   "你是財報解讀助理。")
        rows.append({"id": it["id"], "type": it["type"], "mode": "llm_only", "q": it["q"], **score(t, it, reg), "text": t})
        # wiki_loop（ask 內部會記錄每一輪）
        r = assistant.ask(it["q"])
        gap = bool(r.get("gap"))
        final = r.get("text", r["answer_md"])
        # wiki_raw = 第 1 輪輸出：從 rounds 取第 1 輪的錯誤數
        first = r["rounds"][0] if r.get("rounds") else None
        rows.append({"id": it["id"], "type": it["type"], "mode": "wiki_loop", "q": it["q"], **score(final, it, reg, gap),
                     "first_round_errors": first["errors"] if first else 0, "repair_rounds": max(0, len([x for x in r.get("rounds", []) if x["round"] != "drop"]) - 1),
                     "dropped": len(r.get("dropped", [])), "text": final})
        if first:
            rows.append({"id": it["id"], "type": it["type"], "mode": "wiki_raw", "q": it["q"],
                         "numbers": first["numbers"], "numbers_traced": first["numbers_ok"], "quotes": first["quotes"],
                         "quotes_ok": first["quotes_ok"], "issues": first["errors"], "advice": None,
                         "expect_hit": None, "gap_ok": None, "text": ""})
        print(f"{it['id']} done")
    summary = summarize(rows)
    Path(ROOT / out_dir).mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d-%H%M")
    fp = ROOT / out_dir / f"accuracy-{label or stamp}.csv"
    with fp.open("w", encoding="utf-8-sig", newline="") as f:
        keys = sorted({k for r in rows for k in r}, key=lambda k: (k != "id", k != "mode", k))
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)
    with (ROOT / "logs" / "runs.jsonl").open("a", encoding="utf-8") as f:
        f.write(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "eval-accuracy", "label": label,
                            "llm": f"{assistant.llm.provider}/{assistant.llm.model}", "summary": summary}, ensure_ascii=False) + "\n")
    return {"summary": summary, "csv": str(fp), "rows": rows}


def summarize(rows: List[Dict]) -> Dict:
    out = {}
    for mode in ("llm_only", "wiki_raw", "wiki_loop"):
        rs = [r for r in rows if r["mode"] == mode]
        if not rs:
            continue
        n = sum(r["numbers"] or 0 for r in rs)
        q = sum(r["quotes"] or 0 for r in rs)
        eh = [r["expect_hit"] for r in rs if r.get("expect_hit") is not None]
        gp = [r["gap_ok"] for r in rs if r.get("gap_ok") is not None]
        out[mode] = {
            "題數": len(rs),
            "數字可溯源率": round(sum(r["numbers_traced"] or 0 for r in rs) / n, 3) if n else None,
            "引文逐字通過率": round(sum(r["quotes_ok"] or 0 for r in rs) / q, 3) if q else None,
            "預期數字命中率": round(sum(eh) / len(eh), 3) if eh else None,
            "缺口題正確拒答率": round(sum(gp) / len(gp), 3) if gp else None,
            "有錯誤的題數": sum(1 for r in rs if r["issues"]),
            "買賣建議次數": sum(r["advice"] or 0 for r in rs),
        }
    return out


def export_personalization(assistant, questions_path: str = "eval/questions.json", out_dir: str = "eval", seed: int = 7) -> str:
    """同一題產生新手版與進階版，以 A/B 隨機順序匯出，給同學盲評（哪個好懂？哪個夠深？）。"""
    items = [x for x in json.loads(Path(ROOT / questions_path).read_text(encoding="utf-8")) if x["type"] != "gap"]
    rnd = random.Random(seed)
    keep = assistant.profile.level
    rows, key = [], []
    for it in items:
        ans = {}
        for lv in ("新手", "進階"):
            assistant.profile.level = lv
            ans[lv] = assistant.ask(it["q"]).get("answer_md", "")
        order = ["新手", "進階"]
        rnd.shuffle(order)
        rows.append({"id": it["id"], "question": it["q"], "A": ans[order[0]], "B": ans[order[1]],
                     "哪個比較好懂(A/B)": "", "哪個資訊比較完整(A/B)": "", "備註": ""})
        key.append({"id": it["id"], "A": order[0], "B": order[1]})
    assistant.profile.level = keep
    assistant.save()
    Path(ROOT / out_dir).mkdir(exist_ok=True)
    fp = ROOT / out_dir / "personalization_blind.csv"
    with fp.open("w", encoding="utf-8-sig", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(rows[0]))
        w.writeheader()
        w.writerows(rows)
    (ROOT / out_dir / "personalization_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
    return str(fp)
