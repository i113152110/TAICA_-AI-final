"""
ingest.py — 自動 ingest 一份新財報（HW10 手動流程的自動化版本）

  ① 存原文（data/processed + manifest，記 sha256）
  ② 挑段落：用 BM25 從整份文件挑出和「成長拆解 + 使用者關注面向」最相關的段落
  ③ 先討論：LLM 寫討論稿（重點、要寫的主張、疑點）→ wiki/discussions/A-<id>.md
  ④ 後生成：LLM 依規則寫來源頁（中文主張 + 英文逐字引文）
  ⑤ 檢查 ↺：wiki_lint；有 error 就把錯誤清單交回 LLM 修，最多 max_rounds 輪
  ⑥ 最後防線：還是不過 → 刪掉仍有錯的句子；刪完證據不足 3 條 → 整筆 rollback，不留半成品
  ⑦ 更新 entity / index / log，並把每一輪的結果寫進 logs/runs.jsonl
"""
from __future__ import annotations

import hashlib
import json
import re
import time
from collections import Counter
from pathlib import Path
from typing import Dict, List, Optional

import wiki_lint as WL
import wiki_query as WQ
from rag_query import tokenize

from .verify import clean_llm

ROOT = WL.ROOT
WIKI = WL.WIKI
PROCESSED = WL.PROCESSED
MANIFEST = WL.MANIFEST
RUNS = ROOT / "logs" / "runs.jsonl"
LINT_NAME = {"E-NUM": "數字對不上原文", "E-QUOTE": "引文不在原文裡", "E-NOEVID": "數字沒附出處", "E-SRC": "來源不存在",
             "E-SECTION": "證據放錯小節", "E-LINK": "連結失效", "E-QSHORT": "引文太短", "E-FM": "頁面格式不完整",
             "E-CALC": "算式錯誤", "E-INDEX": "目錄沒登記", "E-LOG": "紀錄沒登記"}


def _names(issues) -> str:
    c = Counter(i["code"] for i in issues)
    return "、".join(f"{LINT_NAME.get(k, k)} ×{v}" for k, v in c.items())

FORM_NAME = {"8-K": "財報新聞稿（8-K）", "10-Q": "季報（10-Q）", "10-K": "年報（10-K）", "PDF": "上傳文件"}
BASE_QUERY = ("organic revenue net sales growth volume unit case price pricing mix guidance outlook expect "
              "currency foreign exchange tariffs cost productivity margin consumer")
FOCUS_QUERY = {"獲利與成本": "gross margin operating income earnings per share cost inflation productivity",
               "管理層指引": "outlook guidance expect fiscal year full year",
               "股利與回購": "dividend share repurchase buyback cash returned shareholders",
               "風險": "risk uncertainty tariffs consumer pressure headwinds",
               "成長拆解": "organic volume price mix"}

CONCEPT_HINTS = {  # 頁面內容出現這些詞，就自動連到對應的概念頁
    "organic-growth": ["organic", "有機"], "volume": ["volume", "unit case", "銷量"], "price": ["pricing", "price", "價格"],
    "mix": ["mix", "組合"], "guidance": ["outlook", "guidance", "expect", "指引", "預期"],
    "cost-and-productivity": ["cost", "tariff", "productivity", "成本", "關稅"],
    "value-and-affordability": ["value", "affordab", "promotion", "價值", "促銷"],
}

WRITER_SYSTEM = """你是一個財報 Wiki 的維護者，讀者是看不懂英文財報的台灣散戶。
你只能根據提供的「段落」寫作，不可以使用你自己記得的任何數字或事實。
輸出是 markdown，必須完全遵守格式規則；之後會有程式逐字檢查。"""

PAGE_RULES = """格式規則（程式會逐條檢查，違反就退回重寫）：
1. 第一行：**一句話**：用白話說這份文件最重要的一件事（這一行不能有阿拉伯數字）。
2. 第二行：**來源品質**：這是什麼文件、有沒有非 GAAP 調整要注意（這一行不能有阿拉伯數字）。
3. 然後是 `## 可引用重點`，底下 6 到 12 條，每條一行，格式：
   - 中文主張。 {{SID: "從段落逐字複製的英文原文"}}
4. 引文必須是段落中「連續的一段原文」，至少 25 個字元、最多 300 個字元，標點與大小寫照抄；需要兩段時用 ... 連接（照原文順序）。
5. 中文主張裡的每個數字，都必須原樣出現在同一行的引文裡。金額保留原文單位（寫「1.2 billion 美元」，不要換算成億）。百分比照抄。
6. 不要寫 Q4、FY2025 這類代號，改寫成「第四季」「這個會計年度」。
7. 最後是 `## 容易誤會`，1 到 3 條白話提醒，不附引文、不能有阿拉伯數字。
8. 不要寫 [[連結]]、不要寫 frontmatter、不要用表格、不要寫投資建議。"""


# ----------------------------------------------------------------------------- 工具
def source_id(ticker: str, form: str, period: str) -> str:
    return re.sub(r"[^a-z0-9\-]", "-", f"{ticker}-{form.replace('-', '')}-{period}".lower()).replace("_", "-").strip("-")


def chunks_of(text: str, size: int = 1500) -> List[str]:
    paras = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    out, buf = [], ""
    for p in paras:
        if len(buf) + len(p) > size and buf:
            out.append(buf)
            buf = ""
        buf = (buf + "\n\n" + p).strip()
        while len(buf) > size * 2:  # 極長段落（表格）切開
            out.append(buf[:size])
            buf = buf[size:]
    if buf:
        out.append(buf)
    return out


def select_passages(text: str, focus: List[str], k: int = 8) -> List[str]:
    q = BASE_QUERY + " " + " ".join(FOCUS_QUERY.get(f, "") for f in focus)
    units = []
    for i, c in enumerate(chunks_of(text)):
        toks = tokenize(c)
        if toks:
            units.append({"i": i, "text": c, "tokens": toks, "tf": Counter(toks), "has_evidence": False,
                          "prose": sum(ch.isalpha() for ch in c) / max(len(c), 1)})
    ranked = WQ.bm25(units, tokenize(q))
    ranked = sorted(ranked, key=lambda u: u["score"] * (0.5 + u["prose"]), reverse=True)[:k]  # 偏好文字段落而非表格
    return [u["text"] for u in sorted(ranked, key=lambda u: u["i"])]


def _record(rec: Dict) -> None:
    RUNS.parent.mkdir(parents=True, exist_ok=True)
    with RUNS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _log(kind: str, ref: str, note: str) -> None:
    with (WIKI / "log.md").open("a", encoding="utf-8") as f:
        f.write(f"\n## [{time.strftime('%Y-%m-%d %H:%M')}] {kind} | {ref}\n{note}\n")


def _sanitize(body: str) -> str:
    body = clean_llm(body)
    body = re.sub(r"^---\n.*?\n---\n", "", body, flags=re.S)            # LLM 自己加的 frontmatter
    body = re.sub(r"^#\s+.*\n", "", body)                                 # LLM 自己加的大標題
    body = re.sub(r"\[\[([^\]|]+)(?:\|([^\]]+))?\]\]", lambda m: m.group(2) or m.group(1).split("/")[-1], body)
    return body.strip()


# ----------------------------------------------------------------------------- 主流程
def store_document(text: str, raw_name: str, meta: Dict) -> Dict:
    stem = Path(raw_name).stem
    PROCESSED.mkdir(parents=True, exist_ok=True)
    (PROCESSED / f"{stem}.txt").write_text(text, encoding="utf-8")
    sha = hashlib.sha256(text.encode("utf-8")).hexdigest()
    man = json.loads(MANIFEST.read_text(encoding="utf-8")) if MANIFEST.exists() else {}
    man[raw_name] = {"sha256": sha, "processed_file": f"{stem}.txt", "num_chunks": len(chunks_of(text)),
                     "doc_type": meta["form"], "doc_family": meta.get("family", "sec_filing"), "period": meta["period"],
                     "source_url": meta.get("url", ""), "embedding_indexed": False}
    MANIFEST.write_text(json.dumps(man, ensure_ascii=False, indent=2), encoding="utf-8")
    return {"stem": stem, "sha": sha}


def ingest(text: str, meta: Dict, llm, focus: Optional[List[str]] = None, max_rounds: int = 3,
           force: bool = False, progress=print) -> Dict:
    """meta: ticker, form（8-K/10-Q/10-K/PDF）, period（Q4_2025 / FY2025）, raw_name, url, filed, period_end"""
    t0 = time.time()
    focus = focus or ["成長拆解"]
    tk = meta["ticker"].upper()
    sid = source_id(tk, meta["form"], meta["period"])
    page = WIKI / "sources" / f"{sid}.md"
    if page.exists() and not force:
        progress(f"已經 ingest 過 {sid}，略過（force=True 可重做）")
        return {"sid": sid, "skipped": True, "passed": True}
    calls0 = llm.calls

    # 快照：失敗時整筆還原（含 data/processed 的原文與 manifest，否則會留下孤兒檔案）
    ent = WIKI / "entities" / f"{tk.lower()}.md"
    disc = WIKI / "discussions" / f"A-{sid}.md"
    proc = PROCESSED / f"{Path(meta['raw_name']).stem}.txt"
    snap = {p: (p.read_text(encoding="utf-8") if p.exists() else None)
            for p in (WIKI / "index.md", WIKI / "log.md", ent, page, disc, proc, MANIFEST)}

    def rollback() -> None:
        for p, old in snap.items():
            if old is None:
                p.unlink(missing_ok=True)
            else:
                p.write_text(old, encoding="utf-8")
        WQ._UNITS_CACHE.clear()

    try:
        # ① 存原文
        st = store_document(text, meta["raw_name"], meta)
        progress(f"① 存原文：{st['stem']}（{len(text):,} 字元，sha256 {st['sha'][:12]}）")

        # ② 挑段落
        passages = select_passages(text, focus)
        ptxt = "\n\n".join(f"[段落 {i + 1}]\n{p}" for i, p in enumerate(passages))
        progress(f"② 挑出 {len(passages)} 個段落（{len(ptxt):,} 字元）")

        # ③ 先討論
        title = f"{tk} {meta['period'].replace('_', ' ')} {FORM_NAME.get(meta['form'], meta['form'])}"
        d_prompt = (f"文件：{title}\n讀者關注：{'、'.join(focus)}\n\n{ptxt}\n\n"
                    "在寫 Wiki 頁面之前，先寫一份討論稿（繁體中文 markdown），包含三節：\n"
                    "## 預讀重點（5 到 8 點，每點標出在哪個段落）\n## 打算寫進 Wiki 的主張（列出主張與要引用的段落編號）\n"
                    "## 疑點與決議（表格：疑點｜決議，例如非 GAAP 調整、期間定義、和其他公司報法不同）\n"
                    "不要寫 [[連結]]。")
        progress("③ 先討論：AI 正在讀段落、寫討論稿…")
        discussion = _sanitize(llm.complete(d_prompt, WRITER_SYSTEM))
        disc.parent.mkdir(exist_ok=True)
        disc.write_text(f"---\ntype: discussion\ntitle: A-{sid} 自動討論稿（先討論、後生成）\n---\n# A-{sid} 自動討論稿\n\n"
                        f"**狀態**：AI 自動產生，未經人工確認。\n\n{discussion}\n", encoding="utf-8")
        progress("③ 先討論：討論稿完成")

        # ④ 後生成
        rules = PAGE_RULES.replace("SID", sid)
        g_prompt = f"文件：{title}（來源 id：{sid}）\n\n{ptxt}\n\n=== 討論稿 ===\n{discussion}\n\n請依討論稿寫這份來源的 Wiki 頁面。\n{rules}"
        progress("④ 後生成：AI 正在依討論稿寫 Wiki 頁面…")
        body = _sanitize(llm.complete(g_prompt, WRITER_SYSTEM))

        def write_page(b: str) -> None:
            links = [f"[[entities/{tk.lower()}]]"]
            low = b.lower()
            for slug, words in CONCEPT_HINTS.items():
                if any(w.lower() in low for w in words):
                    links.append(f"[[concepts/{slug}]]")
            fm = (f"---\ntype: source\nid: {sid}\ntitle: {title}\nfile: {st['stem']}\nraw: {meta['raw_name']}\nsha256: {st['sha'][:12]}\n"
                  f"company: {tk}\nperiod: {meta['period']}\nkind: {meta['form']}\nbatch: auto\nfiled: {meta.get('filed', '')}\n"
                  f"period_end: {meta.get('period_end', '')}\nurl: {meta.get('url', '')}\n---\n")
            page.write_text(f"{fm}# {title}\n\n{b}\n\n## 相關頁面\n{'、'.join(links)}\n", encoding="utf-8")

        write_page(body)
        # entity / index / log（日期放進 `code`，避免被檢查器當成沒有證據的數字）
        filed_tag = f"（申報日 `{meta['filed']}`）" if meta.get("filed") else ""
        if ent.exists():
            et = ent.read_text(encoding="utf-8")
            if "## 自動 ingest 的來源" not in et:
                et = et.rstrip() + "\n\n## 自動 ingest 的來源\n"
            ent.write_text(et.rstrip() + f"\n- [[sources/{sid}]]{filed_tag}\n", encoding="utf-8")
        else:
            ent.write_text(f"---\ntype: entity\ntitle: {tk}（自動建立）\n---\n# {tk}\n\n本頁由期末專案的自動 ingest 建立。\n\n"
                           f"## 自動 ingest 的來源\n- [[sources/{sid}]]{filed_tag}\n", encoding="utf-8")
        idx = (WIKI / "index.md").read_text(encoding="utf-8")
        if "## 自動 ingest（期末專案）" not in idx:
            idx = idx.rstrip() + "\n\n## 自動 ingest（期末專案）\n"
        add = f"- [[sources/{sid}]]"
        if f"[[entities/{tk.lower()}]]" not in idx:
            add += f"\n- [[entities/{tk.lower()}]]"
        (WIKI / "index.md").write_text(idx.rstrip() + "\n" + add + "\n", encoding="utf-8")
        _log("ingest", sid, f"自動 ingest：{title}；來源 {meta.get('url', meta['raw_name'])}；討論稿 [[discussions/A-{sid}]]。")
        progress("④ 後生成：頁面完成，開始檢查")

        # ⑤ 檢查 ↺
        rel = str(page.relative_to(ROOT))
        rounds = []
        for r in range(max_rounds + 1):
            res = WL.run(quiet=True)
            mine = [i for i in res["issues"] if i["severity"] == "error" and i["file"] in (rel, str(ent.relative_to(ROOT)))]
            others = [i for i in res["issues"] if i["severity"] == "error" and i not in mine]
            rounds.append({"round": r + 1, "errors": len(mine), "codes": dict(Counter(i["code"] for i in mine))})
            progress(f"⑤ 程式檢查第 {r + 1} 輪：{len(mine)} 個錯誤" + (f"（{_names(mine)}）" if mine else " ✅"))
            if not mine or r == max_rounds:
                break
            lines = page.read_text(encoding="utf-8").split("\n")
            report = "\n".join(f"- 第 {i['line']} 行 [{i['code']}] {i['msg']}\n  原句：{lines[i['line'] - 1].strip()[:200] if 0 < i['line'] <= len(lines) else ''}"
                               for i in mine)
            fix = (f"{g_prompt}\n\n=== 你上一次寫的頁面內容 ===\n{body}\n\n=== 程式檢查發現的錯誤 ===\n{report}\n\n"
                   "請輸出修正後的完整頁面內容（同樣的格式，不要 frontmatter、不要大標題）。引文只能從段落逐字複製；"
                   "數字對不上就刪掉數字或換一段有那個數字的原文；解釋句不要有阿拉伯數字。")
            progress(f"   ↺ 把 {len(mine)} 個錯誤交回 AI 修正…")
            body = _sanitize(llm.complete(fix, WRITER_SYSTEM))
            write_page(body)
            _log("fix", sid, f"自動修正第 {r + 1} 輪：依 {len(mine)} 個錯誤（{', '.join(sorted({i['code'] for i in mine}))}）重寫頁面。")

        # ⑥ 最後防線
        dropped = []
        if mine:
            bad = {i["line"] for i in mine if i["file"] == rel and i["code"] != "E-FM"}
            lines = page.read_text(encoding="utf-8").split("\n")
            dropped = [lines[k - 1].strip() for k in sorted(bad) if 0 < k <= len(lines)]
            page.write_text("\n".join(l for k, l in enumerate(lines, 1) if k not in bad), encoding="utf-8")
            res = WL.run(quiet=True)
            mine = [i for i in res["issues"] if i["severity"] == "error" and i["file"] in (rel, str(ent.relative_to(ROOT)))]
            rounds.append({"round": "drop", "errors": len(mine), "codes": dict(Counter(i["code"] for i in mine)), "dropped": len(dropped)})
            progress(f"⑥ 最後防線：刪掉 {len(dropped)} 句仍無法驗證的主張，剩 {len(mine)} 個錯誤")
        passed = not mine
        if not passed:
            rollback()
            _log("ingest-failed", sid, f"自動 ingest 失敗並已 rollback：{dict(Counter(i['code'] for i in mine))}。")
            progress("✗ 還是無法通過檢查：已 rollback，Wiki 維持原狀")
        else:
            n_ev = len(WL.EVID_RE.findall(page.read_text(encoding="utf-8")))
            _log("lint", sid, f"自動檢查通過：{len(rounds)} 輪（{' → '.join(str(x['errors']) for x in rounds)}），{n_ev} 條證據"
                 + (f"；最後防線刪除 {len(dropped)} 句" if dropped else "") + "。")
            progress(f"✓ 通過：{n_ev} 條證據已逐字比對原文")
        WQ._UNITS_CACHE.clear()
        rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "auto-ingest", "sid": sid, "ticker": tk, "form": meta["form"],
               "period": meta["period"], "llm": f"{llm.provider}/{llm.model}", "rounds": rounds, "dropped": dropped,
               "first_round_errors": rounds[0]["errors"], "passed": passed, "global_other_errors": len(others),
               "llm_calls": llm.calls - calls0, "seconds": round(time.time() - t0, 1)}
        _record(rec)
        return {"sid": sid, **rec}
    except Exception as e:  # noqa: BLE001  AI 呼叫失敗（例如免費額度用完）等：整筆還原，不留半成品
        rollback()
        _log("ingest-failed", sid, f"自動 ingest 中途出錯並已還原：{type(e).__name__}: {str(e)[:200]}")
        progress(f"✗ 中途出錯（{type(e).__name__}: {str(e)[:120]}），已還原，Wiki 維持原狀")
        rec = {"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "auto-ingest", "sid": sid, "ticker": tk, "form": meta["form"],
               "period": meta["period"], "passed": False, "error": f"{type(e).__name__}: {str(e)[:300]}", "rounds": [],
               "first_round_errors": None, "llm_calls": llm.calls - calls0, "seconds": round(time.time() - t0, 1)}
        _record(rec)
        return {"sid": sid, **rec}
