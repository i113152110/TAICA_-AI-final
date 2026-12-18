"""
assistant.py — 個人化看財報助理（把所有節點串起來）

  a = Assistant(llm, profile_path=".../profile.json")
  a.update_company("KO", "8-K")   # 從 SEC 抓最新財報新聞稿 → 自動 ingest ↺ lint
  a.ask("KO 這季成長是靠漲價還是賣更多？")
  a.brief("KO")                   # 依個人關注面向產生摘要（HTML）
  q = a.new_quiz(); a.grade(q, 2)  # 弱點測驗，答錯會記進 profile
"""
from __future__ import annotations

import html
import json
import random
import re
import time
from pathlib import Path
from typing import Dict, List, Optional

import wiki_lint as WL
import wiki_query as WQ
from rag_query import expand_company_mentions

from . import compare, edgar
from .ingest import ingest, _record
from .profile import CONCEPTS, Profile
from .verify import check_text, clean_llm, generate_verified, load_registry, render_markdown

WIKI = WL.WIKI
NOT_TICKERS = {"EPS", "GAAP", "CEO", "CFO", "FY", "USD", "ETF", "AI", "PE", "ROE", "ROI", "YOY", "QOQ", "SEC", "MD", "PDF",
               "HTML", "OK", "US", "Q", "K", "API", "LLM", "FX", "CPI", "GDP", "EBIT", "EBITDA", "TTM"}

ANSWER_SYSTEM = """你是「個人化英文財報解讀助理」，幫看不懂英文財報的台灣投資人讀第一手資料。
你只能根據提供的 Wiki 證據回答，不能用你自己記得的任何數字或事實。
你只解釋財報，不給任何買賣建議、不預測股價。"""

ANSWER_RULES = """回答規則（程式會逐句檢查，違反會退回重寫）：
1. 用繁體中文，一行一個重點，可以用「- 」開頭。
2. 有數字的句子，句尾必須附上證據標記，直接從下面證據行裡整段複製：{{來源id: "英文原文"}}。不可以改字、不可以自己湊。
3. 句子裡的每個數字都必須原樣出現在同一行的引文裡。要做加減時，寫 <!--calc: 4-3=1-->，且運算元必須在引文裡。
4. 沒有引文的解釋句不能有阿拉伯數字。季度請寫「第四季」，不要寫 Q4。
5. 證據不夠回答的部分，直接說「Wiki 目前沒有這部分的資料」，不要猜。
6. 最後一行固定寫：（以上是財報內容的解讀，不是投資建議）"""


class Assistant:
    def __init__(self, llm, profile_path: str, user_agent: str = ""):
        self.llm = llm
        self.profile_path = profile_path
        self.profile = Profile.load(profile_path)
        if user_agent:
            edgar.USER_AGENT = user_agent

    def save(self) -> None:
        self.profile.save(self.profile_path)

    # ------------------------------------------------------------------ 更新財報
    def update_company(self, ticker: str, form: str = "8-K", max_rounds: int = 3, progress=print,
                       year: Optional[int] = None) -> Dict:
        """year：只用於年報（10-K），抓『會計年度在該年結束』的那一份；不給就抓最新。"""
        tk = ticker.upper()
        cik = edgar.ticker_to_cik(tk)
        if form == "10-K" and year:
            got = edgar.annual_report_for_year(cik, int(year), tk)
        else:
            got = edgar.latest_earnings_release(cik, tk) if form == "8-K" else edgar.latest_periodic(cik, form, tk)
        f = got["filing"]
        progress(f"SEC：{tk} {form} 申報日 {f.filing_date} → {got['url']}")
        text = edgar.html_to_text(edgar._get(got["url"]))
        period = edgar.period_label(form, f.report_date, f.filing_date)
        meta = {"ticker": tk, "form": form, "period": period, "url": got["url"], "filed": f.filing_date,
                "period_end": f.report_date, "raw_name": f"{tk}_{form.replace('-', '')}_{period}_SEC_{Path(got['doc']).stem}.htm"}
        return ingest(text, meta, self.llm, self.profile.focus, max_rounds=max_rounds, progress=progress)

    def ingest_pdf(self, pdf_path: str, ticker: str, form: str, period: str, progress=print) -> Dict:
        """自己上傳的 PDF（例如法說會逐字稿）。form 填 PDF，period 例如 Q4_2025。"""
        from pypdf import PdfReader
        text = "\n\n".join((p.extract_text() or "") for p in PdfReader(pdf_path).pages)
        meta = {"ticker": ticker.upper(), "form": form, "period": period, "url": Path(pdf_path).name, "filed": "",
                "period_end": "", "raw_name": f"{ticker.upper()}_{form}_{period}_UPLOAD_{Path(pdf_path).stem}.pdf"}
        return ingest(text, meta, self.llm, self.profile.focus, progress=progress)

    # ------------------------------------------------------------------ 檢索
    def wiki_companies(self) -> Dict[str, List[Dict]]:
        out: Dict[str, List[Dict]] = {}
        for fm in WQ.source_registry():
            out.setdefault(fm.get("company", "").upper(), []).append(fm)
        return out

    def mentioned_tickers(self, q: str) -> List[str]:
        cands = set(expand_company_mentions(q))
        cands |= {w for w in re.findall(r"\b[A-Z]{1,5}\b", q) if w not in NOT_TICKERS}
        return sorted(cands)

    def retrieve(self, q: str, tickers: List[str], k: int = 14) -> List[Dict]:
        if not WQ._UNITS_CACHE:
            WQ._UNITS_CACHE.extend(WQ.load_units())
        page_company = {f"sources/{fm['id']}": fm.get("company", "").upper() for fm in WQ.source_registry()}
        units = WQ._UNITS_CACHE
        if tickers:
            units = [u for u in units if not u["page"].startswith(("sources/", "entities/"))
                     or page_company.get(u["page"]) in tickers or u["page"].split("/")[-1].upper() in tickers]
        ranked = WQ.bm25(units, WQ.expand_query(q + " " + " ".join(tickers)))
        ev = [u for u in ranked if u["has_evidence"]]
        if tickers:  # 概念頁裡也有別家公司的證據；問特定公司時只留那家公司的引文
            mine = {pid.split("/", 1)[1] for pid, c in page_company.items() if c in tickers}
            ev = [u for u in ev if self._sids(u) <= mine]
        ev = ev[:k]
        ex = [u for u in ranked if not u["has_evidence"] and u["page"].startswith("concepts/")][:3]
        files: Dict[str, List[str]] = {}
        out, seen = [], set()
        for u in ev + ex:
            lines = files.setdefault(u["page"], (WIKI / f"{u['page']}.md").read_text(encoding="utf-8").split("\n"))
            key = WL.EVID_RE.findall(lines[u["line"] - 1]) and tuple(WL.EVID_RE.findall(lines[u["line"] - 1])) or lines[u["line"] - 1]
            if key in seen:
                continue
            seen.add(key)
            out.append({"page": u["page"], "line": u["line"], "raw": lines[u["line"] - 1].strip(), "score": u["score"],
                        "evidence": u["has_evidence"]})
        return out

    def company_evidence(self, tickers: List[str], per_company: int = 10) -> List[Dict]:
        out = []
        for tk in tickers:
            srcs = sorted(self.wiki_companies().get(tk, []), key=lambda fm: (fm.get("filed", ""), fm.get("batch", "")), reverse=True)
            for fm in srcs[:2]:
                lines = (WIKI / "sources" / f"{fm['id']}.md").read_text(encoding="utf-8").split("\n")
                for k, l in enumerate(lines, 1):
                    if WL.EVID_RE.search(l):
                        out.append({"page": f"sources/{fm['id']}", "line": k, "raw": l.strip(), "score": WQ.GAP_SCORE, "evidence": True})
        return out[: per_company * len(tickers)]

    @staticmethod
    def _sids(u: Dict) -> set:
        line = (WIKI / f"{u['page']}.md").read_text(encoding="utf-8").split("\n")[u["line"] - 1]
        return {sid for sid, _ in WL.EVID_RE.findall(line)}

    # ------------------------------------------------------------------ 問答
    def ask(self, q: str, max_rounds: int = 2) -> Dict:
        t0 = time.time()
        self.profile.record_question(q)
        self.save()
        known = self.wiki_companies()
        tickers = self.mentioned_tickers(q)
        missing = [t for t in tickers if t not in known]
        if missing:
            msg = (f"Wiki 裡還沒有 **{'、'.join(missing)}** 的財報。請先到「更新財報」把它抓進來"
                   f"（程式會讀 SEC 原文、整理成 Wiki、檢查通過後才能回答）。")
            _record({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "ask", "q": q, "gap": f"not-ingested:{missing}"})
            return {"answer_md": msg, "gap": "not-ingested", "evidence": [], "rounds": [], "dropped": []}
        period_gap = WQ.detect_period_gap(q, WQ.source_registry())
        tks = [t for t in tickers if t in known]
        evid = self.retrieve(q, tks)
        if tks and not period_gap and (not evid or evid[0]["score"] < WQ.GAP_SCORE):
            evid = self.company_evidence(tks)  # 問得很籠統（「這季怎麼樣」）：改用該公司最新來源的全部重點
        if not evid or (evid[0]["score"] < WQ.GAP_SCORE and not tks) or period_gap:
            msg = "Wiki 目前沒有足夠的資料回答這個問題。" + (f"（{period_gap}）" if period_gap else "") + \
                  "\n\n可以試著換個問法，或先 ingest 相關的財報。"
            _record({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "ask", "q": q, "gap": period_gap or "low-score"})
            return {"answer_md": msg, "gap": period_gap or "low-score", "evidence": evid, "rounds": [], "dropped": []}
        ev_txt = "\n".join(f"[{e['page']}] {e['raw']}" for e in evid)
        prompt = (f"讀者設定：\n{self.profile.style_guide()}\n\n問題：{q}\n\n=== 可用證據（Wiki）===\n{ev_txt}\n\n{ANSWER_RULES}")
        res = generate_verified(self.llm, ANSWER_SYSTEM, prompt, load_registry(), max_rounds)
        _record({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "ask", "q": q, "level": self.profile.level,
                 "llm": f"{self.llm.provider}/{self.llm.model}", "rounds": res["rounds"], "dropped": len(res["dropped"]),
                 "first_round_errors": res["first_round_errors"], "passed": res["passed"], "seconds": round(time.time() - t0, 1)})
        pages = sorted({e["page"] for e in evid})
        md = render_markdown(res["text"])
        if res["dropped"]:
            md += f"\n\n<sub>檢查器刪掉了 {len(res['dropped'])} 句無法對上原文的內容。</sub>"
        return {"answer_md": md, "text": res["text"], "gap": "", "evidence": evid, "pages": pages,
                "rounds": res["rounds"], "dropped": res["dropped"], "passed": res["passed"]}

    # ------------------------------------------------------------------ 個人化摘要
    def brief(self, ticker: str, xbrl: Optional[List[Dict]] = None, out_dir: str = "briefs") -> Dict:
        tk = ticker.upper()
        srcs = sorted(self.wiki_companies().get(tk, []), key=lambda fm: (fm.get("filed", ""), fm.get("batch", "")), reverse=True)
        if not srcs:
            return {"html": "", "md": f"Wiki 還沒有 {tk}，請先更新財報。"}
        lines = []
        for fm in srcs[:3]:
            for l in (WIKI / "sources" / f"{fm['id']}.md").read_text(encoding="utf-8").split("\n"):
                if WL.EVID_RE.search(l):
                    lines.append(f"[{fm['id']}｜{fm.get('title', '')}] {l.strip()}")
        prompt = (f"讀者設定：\n{self.profile.style_guide()}\n\n請替讀者寫 {tk} 的財報重點摘要。\n"
                  f"格式：\n## 一句話\n（一行，附引文）\n## 重點\n（4 到 7 行，依讀者最在意的面向排序）\n"
                  f"## 下次財報可以留意\n（2 到 3 行，白話，不能有阿拉伯數字）\n\n=== 可用證據 ===\n" + "\n".join(lines[:40]) +
                  f"\n\n{ANSWER_RULES}")
        res = generate_verified(self.llm, ANSWER_SYSTEM, prompt, load_registry())
        h = render_brief_html(tk, res["text"], srcs[:3], self.profile, xbrl)
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        fp = Path(out_dir) / f"{tk}-{time.strftime('%Y%m%d')}.html"
        fp.write_text(h, encoding="utf-8")
        _record({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "brief", "ticker": tk, "rounds": res["rounds"],
                 "passed": res["passed"], "dropped": len(res["dropped"])})
        return {"html": h, "path": str(fp), "md": render_markdown(res["text"]), "rounds": res["rounds"]}

    # ------------------------------------------------------------------ 財報數字比較
    def compare(self, ticker: str, period: str = "year", mode: str = "yoy", out_dir: str = "briefs",
                explain: bool = True, vs_year: Optional[int] = None) -> Dict:
        """抓一次 SEC XBRL，由程式計算；AI 只解釋表格。
        period："year"（會計年度）/ "quarter"（單季）；mode："latest"（只看最新）/ "yoy"（最新 vs 一年前同期）"""
        tk = ticker.upper()
        r = compare.compare_periods(edgar.ticker_to_cik(tk), tk, period, mode, vs_year=vs_year)
        e = compare.explain(self.llm, self.profile, r) if explain else {"text": "", "rounds": [], "passed": True, "dropped": []}
        h = compare.to_html(r, e["text"])
        Path(out_dir).mkdir(parents=True, exist_ok=True)
        fp = Path(out_dir) / f"{tk}-{r['period']}-{r['mode']}{('-' + str(vs_year)) if vs_year else ''}-{time.strftime('%Y%m%d')}.html"
        fp.write_text(h, encoding="utf-8")
        _record({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "compare", "ticker": tk, "period": period, "mode": mode,
                 "latest_end": r["latest_end"], "prior_end": r["prior_end"], "rows": len(r["rows"]), "flags": r["flags"],
                 "rounds": e["rounds"], "passed": e["passed"], "dropped": len(e["dropped"])})
        return {**r, "explanation": e["text"], "rounds": e["rounds"], "dropped": e["dropped"], "html": h, "path": str(fp)}

    # ------------------------------------------------------------------ 年報對照：最新年報 vs 自選年份
    def compare_reports(self, ticker: str, year: int, progress=print, out_dir: str = "briefs") -> Dict:
        """讀最新年報 + 自選某一年的年報：
        ① 兩份年報都 ingest 進 Wiki（已經有就略過）② 數字：程式比較兩年（含年均成長）③ 說法：AI 對照兩年管理層的說法（附兩年原文）"""
        tk, year = ticker.upper(), int(year)
        out: Dict = {"ticker": tk, "year": year}
        progress(f"━━ ① 讀最新年報（{tk} 10-K）")
        new = self.update_company(tk, "10-K", progress=progress)
        progress(f"━━ ① 讀 FY{year} 年報（{tk} 10-K）")
        old = self.update_company(tk, "10-K", progress=progress, year=year)
        out["ingest"] = {"latest": new, "old": old}
        progress("━━ ② 數字對照：程式從 SEC XBRL 計算（不經 AI）")
        try:
            out["numbers"] = self.compare(tk, vs_year=year, out_dir=out_dir)
            progress(f"   最新 {out['numbers']['latest_label']} vs {out['numbers']['prior_label']}，相隔約 {out['numbers']['years_apart']} 年")
        except Exception as e:  # noqa: BLE001
            out["numbers"] = None
            progress(f"   數字對照失敗：{e}")
        if new.get("passed") and old.get("passed") and new["sid"] != old["sid"]:
            progress("━━ ③ 說法對照：AI 比較兩份年報裡管理層怎麼說（每句附原文，程式逐字核對）")
            try:
                out["text"] = self.compare_text(tk, new["sid"], old["sid"])
                r0 = out["text"]["rounds"][0] if out["text"]["rounds"] else {"errors": 0}
                progress(f"   第 1 版 {r0['errors']} 個問題 → 最後 {out['text']['rounds'][-1]['errors'] if out['text']['rounds'] else 0} 個")
            except Exception as e:  # noqa: BLE001
                out["text"] = None
                progress(f"   說法對照失敗：{type(e).__name__}: {str(e)[:120]}")
        else:
            out["text"] = None
            progress("   有一份年報沒有成功寫進 Wiki，略過說法對照")
        return out

    def compare_text(self, tk: str, sid_new: str, sid_old: str, max_rounds: int = 2) -> Dict:
        def ev(sid):
            p = WIKI / "sources" / f"{sid}.md"
            return [l.strip() for l in p.read_text(encoding="utf-8").split("\n") if WL.EVID_RE.search(l)]
        reg = {fm["id"]: fm for fm in WQ.source_registry()}
        ln, lo = reg.get(sid_new, {}).get("period", sid_new), reg.get(sid_old, {}).get("period", sid_old)
        prompt = (f"讀者設定：\n{self.profile.style_guide()}\n\n請對照 {tk} 兩份年報裡管理層的說法：最新年報（{ln}）與較早的年報（{lo}）。\n"
                  "格式（每節 1 到 3 行）：\n## 兩年都強調的\n（每行附兩個證據標記：一個來自最新年報、一個來自較早年報）\n"
                  "## 最新年報新出現或變得更重要的\n（附最新年報的證據標記）\n## 較早年報提到、最新年報少提的\n（附較早年報的證據標記）\n"
                  "只能根據下面的證據；證據不夠就寫「這兩份年報被挑出的段落裡沒有足夠資料」。\n\n"
                  f"=== 最新年報證據（{sid_new}）===\n" + "\n".join(ev(sid_new)[:20]) +
                  f"\n\n=== 較早年報證據（{sid_old}）===\n" + "\n".join(ev(sid_old)[:20]) + f"\n\n{ANSWER_RULES}")
        res = generate_verified(self.llm, ANSWER_SYSTEM, prompt, load_registry(), max_rounds)
        _record({"time": time.strftime("%Y-%m-%d %H:%M:%S"), "stage": "compare-text", "ticker": tk, "new": sid_new, "old": sid_old,
                 "rounds": res["rounds"], "passed": res["passed"], "dropped": len(res["dropped"])})
        md = render_markdown(res["text"]) + "\n\n<sub>說明：只比較兩份年報中被程式挑出的相關段落（每份約一萬字），不是全文逐頁比對。</sub>"
        return {"md": md, "text": res["text"], "rounds": res["rounds"], "dropped": res["dropped"], "passed": res["passed"]}

    def compare_year(self, ticker: str, out_dir: str = "briefs", explain: bool = True) -> Dict:
        return self.compare(ticker, "year", "yoy", out_dir, explain)

    # ------------------------------------------------------------------ 弱點測驗
    def new_quiz(self, concept: Optional[str] = None) -> Dict:
        weak = sorted(self.profile.weak, key=lambda k: -self.profile.weak[k])
        concept = concept or (weak[0] if weak and random.random() < 0.7 else random.choice(list(CONCEPTS)))
        page = (WIKI / "concepts" / f"{concept}.md").read_text(encoding="utf-8")
        prompt = (f"根據下面這個 Wiki 概念頁，出一題四選一的選擇題，測驗讀者是否真的理解「{CONCEPTS[concept]}」。\n"
                  f"讀者程度：{self.profile.level}。題目要用情境判斷（例如給一段公司說法，問代表什麼），不要考背誦。\n"
                  "只輸出 JSON：{\"question\": \"...\", \"options\": [\"...\",\"...\",\"...\",\"...\"], \"answer\": 0到3, "
                  "\"explanation\": \"一到兩句，可以附 {{來源id: \\\"原文\\\"}}\"}\n"
                  "題目與選項不要有 Wiki 沒有的數字。\n\n=== 概念頁 ===\n" + page)
        for _ in range(3):
            raw = clean_llm(self.llm.complete(prompt, ANSWER_SYSTEM))
            try:
                q = json.loads(raw[raw.index("{"): raw.rindex("}") + 1])
                assert len(q["options"]) == 4 and int(q["answer"]) in range(4)
                issues, _ = check_text(q["explanation"], load_registry())
                if issues:
                    raise ValueError(issues[0]["msg"])
                q.update(concept=concept, concept_name=CONCEPTS[concept], answer=int(q["answer"]))
                return q
            except Exception as e:  # noqa: BLE001
                prompt += f"\n\n上一次的輸出不合格（{e}），請重新輸出合法 JSON。"
        raise RuntimeError("出題失敗")

    def grade(self, quiz: Dict, choice: int) -> Dict:
        ok = int(choice) == quiz["answer"]
        self.profile.record_quiz(quiz["concept"], ok, quiz["question"])
        self.save()
        return {"correct": ok, "answer": quiz["options"][quiz["answer"]], "explanation_md": render_markdown(quiz["explanation"]),
                "weak": self.profile.weak_names()}


# ----------------------------------------------------------------------------- 摘要 HTML
def render_brief_html(tk: str, text: str, srcs: List[Dict], prof: Profile, xbrl: Optional[List[Dict]]) -> str:
    body = []
    for line in text.split("\n"):
        s = line.strip()
        if not s:
            continue
        if s.startswith("## "):
            body.append(f"<h2>{html.escape(s[3:])}</h2>")
            continue
        evs = WL.EVID_RE.findall(s)
        claim = WL.CALC_RE.sub("", WL.EVID_RE.sub("", s)).lstrip("- ").strip()
        q = "".join(f'<blockquote lang="en">“{html.escape(x)}”<cite>{html.escape(i)}</cite></blockquote>' for i, x in evs)
        body.append(f"<div class=\"pt\"><p>{html.escape(claim)}</p>{q}</div>")
    xb = ""
    if xbrl:
        def yoy(r):
            return "" if r.get("yoy_pct") is None else f"{r['yoy_pct']:+.1f}%"
        rows = "".join(f"<tr><td>{r['start']} → {r['end']}</td><td class=n>{r['usd'] / 1e9:,.2f}</td>"
                       f"<td class=n>{yoy(r)}</td><td>{r['form']}</td></tr>" for r in xbrl[:6])
        xb = (f"<h2>SEC XBRL 季度營收（結構化數字，用來交叉核對）</h2><div class=tw><table><tr><th>期間</th><th>營收（十億美元）</th>"
              f"<th>年增率（程式計算）</th><th>表單</th></tr>{rows}</table></div>"
              "<p class=note>這張表直接來自 SEC 的 XBRL 資料，不經過 LLM；年增率是程式用去年同期數字算的。</p>")
    src = "".join(f"<li>{html.escape(fm.get('title', fm['id']))}（申報日 {html.escape(fm.get('filed', '') or '—')}）"
                  + (f' <a href="{html.escape(fm["url"])}">SEC 原文</a>' if fm.get("url", "").startswith("http") else "") + "</li>" for fm in srcs)
    return f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{tk} 財報摘要</title><style>
:root{{--bg:#F3F5F4;--paper:#fff;--ink:#16211E;--muted:#5A6A66;--line:#D6DEDB;--accent:#0A6B5C;--q:#EEF2FA;--qi:#2A3B63}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0C1311;--paper:#151E1B;--ink:#E6EEEB;--muted:#9DB0AA;--line:#27352F;--accent:#4FD1B8;--q:#18223A;--qi:#B8C8F2;color-scheme:dark}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.7 "Noto Sans TC","PingFang TC","Microsoft JhengHei",system-ui,sans-serif;padding:28px max(16px,env(safe-area-inset-left))}}
main{{max-width:720px;margin:0 auto;background:var(--paper);border:1px solid var(--line);border-radius:14px;padding:24px 26px}}
.k{{font:700 12px system-ui;letter-spacing:.08em;color:var(--accent);text-transform:uppercase}}h1{{margin:4px 0 4px;font-size:28px}}
.meta{{color:var(--muted);font-size:14px}}h2{{font-size:19px;margin:24px 0 8px;padding-top:12px;border-top:1px solid var(--line)}}
.pt p{{margin:10px 0 4px}}blockquote{{margin:0 0 6px;padding:6px 12px;background:var(--q);color:var(--qi);border-radius:8px;font:italic 14px/1.5 Georgia,serif}}
cite{{display:block;font:600 11px ui-monospace,monospace;font-style:normal;color:var(--accent);margin-top:2px}}
.tw{{overflow-x:auto}}table{{border-collapse:collapse;font-size:14px;width:100%}}td,th{{padding:6px 10px;border-bottom:1px solid var(--line);text-align:left}}.n{{text-align:right;font-variant-numeric:tabular-nums}}
.note,.foot{{color:var(--muted);font-size:13px}}a{{color:var(--accent)}}</style></head><body><main>
<div class=k>個人化財報摘要 · {html.escape(prof.level)}版</div><h1>{tk}</h1>
<div class=meta>依你的關注面向排序：{html.escape('、'.join(prof.focus))}　·　產生於 {time.strftime('%Y-%m-%d')}</div>
{''.join(body)}{xb}<h2>來源</h2><ul>{src}</ul>
<p class=foot>每一句有數字的內容都附英文原文，並已由程式逐字比對 SEC 原文。本摘要只解讀財報內容，不是投資建議。</p></main></body></html>"""
