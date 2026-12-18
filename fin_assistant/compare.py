"""
compare.py — 財報數字比較（抓一次 SEC XBRL，程式計算，AI 只解釋）

兩個選項可自由搭配：
  period = "year"     最新一個會計年度（10-K）
           "quarter"  最新一季（單季三個月的數字）
  mode   = "latest"   只看最新一期
           "yoy"      最新一期 vs 一年前同期（年度 vs 前一年度；單季 vs 去年同一季）

  r = compare_periods(cik_or_facts, "KO", period="quarter", mode="yoy")
  print(r["md"])                        # 表格（數字與增減全由程式計算）
  e = explain(llm, profile, r)          # AI 白話解讀；解讀裡的每個數字都必須出現在表上

資料：SEC companyfacts（公司申報的 XBRL 結構化數字）。同一期間若被後來的申報重編，取最新申報的值。
"""
from __future__ import annotations

import datetime as dt
import html
import time
from typing import Dict, Optional, Tuple

import wiki_lint as WL

from . import edgar
from .verify import ADVICE_RE, generate_verified

# 指標：(代號, 中文名, 候選 XBRL 標籤, 單位, 顯示方式)
METRICS = [
    ("revenue", "營收", ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                        "RevenueFromContractWithCustomerIncludingAssessedTax"), "USD", "bn"),
    ("gross", "毛利", ("GrossProfit",), "USD", "bn"),
    ("op", "營業利益", ("OperatingIncomeLoss",), "USD", "bn"),
    ("net", "淨利", ("NetIncomeLoss", "ProfitLoss", "NetIncomeLossAvailableToCommonStockholdersBasic"), "USD", "bn"),
    ("eps", "稀釋每股盈餘", ("EarningsPerShareDiluted",), "USD/shares", "usd"),
    ("ocf", "營業現金流", ("NetCashProvidedByUsedInOperatingActivities",), "USD", "bn"),
    ("dps", "每股股利", ("CommonStockDividendsPerShareDeclared", "CommonStockDividendsPerShareCashPaid"), "USD/shares", "usd"),
]
DURATION = {"year": (350, 380), "quarter": (80, 100)}
PERIOD_NAME = {"year": "會計年度", "quarter": "單季"}
MODE_NAME = {"latest": "只看最新一期", "yoy": "最新一期 vs 一年前同期", "pick": "最新年度 vs 自選年度"}


def _days(a: str, b: str) -> int:
    return (dt.date.fromisoformat(b) - dt.date.fromisoformat(a)).days


def period_series(facts: Dict, tags: Tuple[str, ...], unit: str, period: str) -> Dict[str, Dict]:
    """{期末日: 事實}，只取指定長度的期間；同一期末取最新申報（含重編）。
    多個候選標籤時，以「最新期間有值」的標籤為主，避免新舊標籤混用（例如 2018 年營收認列新制前後）。"""
    lo, hi = DURATION[period]
    gaap = facts.get("facts", {}).get("us-gaap", {})
    best: Dict[str, Dict] = {}
    for tag in tags:
        rows: Dict[str, Dict] = {}
        for x in gaap.get(tag, {}).get("units", {}).get(unit, []):
            if not x.get("start"):
                continue
            if period == "year" and not str(x.get("form", "")).startswith("10-K"):
                continue
            if not lo <= _days(x["start"], x["end"]) <= hi:
                continue
            k = x["end"]
            if k not in rows or x.get("filed", "") > rows[k].get("filed", ""):
                rows[k] = {"start": x["start"], "end": x["end"], "val": float(x["val"]), "filed": x.get("filed", ""),
                           "form": x.get("form"), "accn": x.get("accn", ""), "tag": tag}
        if rows and (not best or max(rows) > max(best)):
            best = rows
    return best


def annual_series(facts: Dict, tags: Tuple[str, ...], unit: str) -> Dict[str, Dict]:
    return period_series(facts, tags, unit, "year")


def _fmt(v: Optional[float], kind: str) -> str:
    if v is None:
        return "—"
    if kind == "bn":
        return f"{v / 1e9:,.2f}"
    return f"{v:,.2f}"


def _pct(a: Optional[float], b: Optional[float]) -> Optional[float]:
    if a is None or b is None or a == 0:
        return None
    return round((b / a - 1) * 100 * (1 if a > 0 else -1), 1)


def _label(period: str, s: Dict) -> str:
    return f"FY{s['end'][:4]}" if period == "year" else "單季"


def available_years(cik_or_facts) -> list:
    """XBRL 裡有年度營收的會計年度（以年度結束日的年份標示），新到舊。"""
    facts = cik_or_facts if isinstance(cik_or_facts, dict) else edgar.get_json(
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{int(cik_or_facts):010d}.json")
    return sorted({int(e[:4]) for e in period_series(facts, METRICS[0][2], "USD", "year")}, reverse=True)


def compare_periods(cik_or_facts, ticker: str = "", period: str = "year", mode: str = "yoy",
                    vs_year: Optional[int] = None) -> Dict:
    """vs_year：只用於會計年度，拿最新年度和「自選的某一年」比（mode 會變成 pick）。"""
    if vs_year:
        period, mode = "year", "pick"
    assert period in DURATION and mode in MODE_NAME
    facts = cik_or_facts if isinstance(cik_or_facts, dict) else edgar.get_json(
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{int(cik_or_facts):010d}.json")
    series = {m[0]: period_series(facts, m[2], m[3], period) for m in METRICS}
    if not series["revenue"]:
        raise LookupError(f"XBRL 裡找不到{PERIOD_NAME[period]}營收（可能不是申報 10-K / 10-Q 的公司）")
    latest_end = max(series["revenue"])
    latest = series["revenue"][latest_end]
    prior_end = None
    if mode == "yoy":
        prior_end = next((e for e in sorted(series["revenue"], reverse=True) if 350 <= _days(e, latest_end) <= 380), None)
        if not prior_end:
            raise LookupError("找不到一年前同期的數字")
    elif mode == "pick":
        prior_end = next((e for e in sorted(series["revenue"], reverse=True) if e[:4] == str(vs_year)), None)
        if not prior_end:
            yrs = sorted({int(e[:4]) for e in series["revenue"]}, reverse=True)
            raise LookupError(f"XBRL 沒有 FY{vs_year} 的年度數字；可選的年度：{', '.join(map(str, yrs))}")
        if prior_end == latest_end:
            raise LookupError(f"FY{vs_year} 就是最新年度，請選更早的年份")
    years_apart = round(_days(prior_end, latest_end) / 365.25) if prior_end else 0

    def val(key, end):
        if end is None:
            return None
        s = series[key]
        hit = s.get(end) or next((v for e, v in s.items() if abs(_days(e, end)) <= 7), None)
        return hit["val"] if hit else None

    rows = []
    for key, name, _, _, kind in METRICS:
        a, b = val(key, prior_end), val(key, latest_end)
        if b is None and (mode == "latest" or a is None):
            continue
        cagr = None
        if years_apart > 1 and a and b and a > 0 and b > 0:
            cagr = round(((b / a) ** (1 / years_apart) - 1) * 100, 1)
        rows.append({"key": key, "name": name, "unit": "十億美元" if kind == "bn" else "美元", "prior": a, "latest": b,
                     "prior_s": _fmt(a, kind), "latest_s": _fmt(b, kind), "chg_pct": _pct(a, b),
                     "chg_s": "—" if _pct(a, b) is None else f"{_pct(a, b):+.1f}%",
                     "cagr_s": "—" if cagr is None else f"{cagr:+.1f}%"})
    r = {x["key"]: x for x in rows}
    for key, name in (("gross", "毛利率"), ("op", "營業利益率"), ("net", "淨利率")):
        if key not in r or "revenue" not in r or r[key]["latest"] is None or not r["revenue"]["latest"]:
            continue
        pb = r[key]["latest"] / r["revenue"]["latest"] * 100
        pa = (r[key]["prior"] / r["revenue"]["prior"] * 100) if mode in ("yoy", "pick") and r[key]["prior"] is not None and r["revenue"]["prior"] else None
        rows.append({"key": key + "_m", "name": name, "unit": "%", "prior": pa, "latest": pb,
                     "prior_s": "—" if pa is None else f"{pa:.1f}%", "latest_s": f"{pb:.1f}%", "chg_pct": None,
                     "chg_s": "—" if pa is None else f"{pb - pa:+.1f} 個百分點", "cagr_s": "—"})
    flags = []
    if mode == "pick" and years_apart >= 3:
        flags.append(f"兩個年度相隔約 {years_apart} 年：期間可能有併購、出售事業、股票分割或會計準則改變"
                     "（例如 2018 年營收認列新制），數字變化不一定全來自本業。")
    if mode in ("yoy", "pick"):
        if "eps" in r and "net" in r and r["eps"]["chg_pct"] is not None and r["net"]["chg_pct"] is not None \
                and abs(r["eps"]["chg_pct"] - r["net"]["chg_pct"]) > 40:
            flags.append("每股盈餘和淨利的變化差很多，可能有股票分割或股數大幅變動，每股數字不能直接比。")
        if any(x["prior"] is not None and x["latest"] is not None and (x["prior"] < 0 < x["latest"] or x["latest"] < 0 < x["prior"])
               for x in rows):
            flags.append("有項目由虧轉盈或由盈轉虧，百分比變化的意義有限。")
    if period == "quarter":
        if "ocf" not in r:
            flags.append("季報的現金流量表通常只申報『年初至今』累計數，所以單季模式沒有營業現金流。")
        fy_end = max(period_series(facts, METRICS[0][2], "USD", "year") or {"": None})
        if fy_end and fy_end > latest_end:
            flags.append(f"最新的年報（至 {fy_end}）沒有申報第四季的單季數字，所以這裡顯示的是最近一個有單季數字的季度；"
                         "要看最新數字請改選『會計年度』。")
    res = {"ticker": ticker.upper(), "period": period, "mode": mode, "latest_end": latest_end, "latest_start": latest["start"],
           "prior_end": prior_end, "latest_label": _label(period, latest),
           "prior_label": _label(period, series["revenue"][prior_end]) if prior_end else "",
           "rows": rows, "flags": flags, "time": time.strftime("%Y-%m-%d %H:%M"),
           "title": f"{PERIOD_NAME[period]}・{MODE_NAME[mode]}", "years_apart": years_apart}
    res["md"] = to_markdown(res)
    return res


def one_year(cik_or_facts, ticker: str = "") -> Dict:
    """相容舊介面：會計年度、最新 vs 前一年。"""
    return compare_periods(cik_or_facts, ticker, "year", "yoy")


def to_markdown(r: Dict) -> str:
    if r["mode"] in ("yoy", "pick"):
        if r["mode"] == "pick":
            pa, pb = f"{r['prior_label']}", f"最新 {r['latest_label']}"
        else:
            pa, pb = (f"一年前 {r['prior_label']}", f"最新 {r['latest_label']}") if r["period"] == "year" else ("一年前同季", "最新一季")
        cg = r.get("years_apart", 0) > 1
        lines = [f"| 項目 | 單位 | {pa}（至 {r['prior_end']}） | {pb}（至 {r['latest_end']}） | 變化 |" + (f" 年均（{r['years_apart']} 年） |" if cg else ""),
                 "|---|---|---:|---:|---:|" + ("---:|" if cg else "")]
        lines += [f"| {x['name']} | {x['unit']} | {x['prior_s']} | {x['latest_s']} | {x['chg_s']} |" + (f" {x['cagr_s']} |" if cg else "")
                  for x in r["rows"]]
    else:
        pb = f"最新 {r['latest_label']}" if r["period"] == "year" else "最新一季"
        lines = [f"| 項目 | 單位 | {pb}（{r['latest_start']} 至 {r['latest_end']}） |", "|---|---|---:|"]
        lines += [f"| {x['name']} | {x['unit']} | {x['latest_s']} |" for x in r["rows"]]
    out = "\n".join(lines)
    if r["flags"]:
        out += "\n\n" + "\n".join(f"> ⚠️ {f}" for f in r["flags"])
    out += "\n\n<sub>資料：SEC XBRL companyfacts。數字、增減與利潤率皆由程式計算，未經 AI。</sub>"
    return out


# ----------------------------------------------------------------------------- AI 白話解讀
EXPLAIN_RULES = """寫作規則（程式會檢查，違反就退回重寫）：
1. 繁體中文，3 到 6 行，一行一個重點，用「- 」開頭。
2. 只能使用表格裡出現的數字，而且要照表格的寫法（例如表格寫 47.06 就寫 47.06，寫 +2.3% 就寫 +2.3%）。不要自己加減乘除、不要換算單位。
3. 期間請寫「最新一期」「一年前同期」「最新一季」「最新年度」，不要寫西元年份或日期。
4. 不能給買賣建議、不能預測股價。如果有警示，要提到。
5. 最後一行固定寫：（以上是財報數字的解讀，不是投資建議）"""


def allowed_numbers(r: Dict) -> set:
    allowed = set()
    for line in r["md"].split("\n"):
        allowed |= {abs(v) for _, v in WL.numbers_in_claim(line)}
    for e in filter(None, (r["latest_end"], r["prior_end"], r.get("latest_start"))):
        allowed |= {float(e[:4]), float(int(e[5:7])), float(int(e[8:10]))}
    return allowed


def make_checker(r: Dict):
    allowed = allowed_numbers(r)

    def check(text: str):
        issues = []
        n = ok = 0
        for ln, raw in enumerate(text.split("\n"), 1):
            s = raw.strip()
            if not s:
                continue
            if ADVICE_RE.search(s):
                issues.append({"code": "A-ADVICE", "line": ln, "text": s, "msg": "出現買賣建議"})
            for tok, v in WL.numbers_in_claim(s):
                n += 1
                if abs(v) in allowed:
                    ok += 1
                else:
                    issues.append({"code": "A-TABLE", "line": ln, "text": s, "msg": f"數字 {tok} 不在表上（不能自己算或記）"})
        return issues, {"lines": len([x for x in text.split("\n") if x.strip()]), "numbers": n, "numbers_ok": ok,
                        "quotes": 0, "quotes_ok": 0}
    return check


def _heads(r: Dict):
    """比較表的兩個期間欄位名稱。"""
    if r["mode"] == "pick":
        return r["prior_label"], f"最新 {r['latest_label']}"
    if r["period"] == "year":
        return f"一年前 {r['prior_label']}", f"最新 {r['latest_label']}"
    return "一年前同季", "最新一季"


def explain(llm, profile, r: Dict, max_rounds: int = 2) -> Dict:
    if r["mode"] == "pick":
        task = (f"請用白話告訴讀者，最新年度和 {r['prior_label']} 相比（相隔約 {r['years_apart']} 年）發生了什麼變化："
                "先講營收規模，再講獲利能力（利潤率），最後講現金流與股利（表上有才講）。"
                "相隔多年時，用表上的『年均』欄位說明每年平均變化，並提醒中間可能有併購或會計準則改變。")
    elif r["mode"] == "yoy":
        task = "請用白話告訴讀者，和一年前同期相比發生了什麼變化：先講營收，再講獲利能力（利潤率），最後講現金流與股利（表上有才講）。"
    else:
        task = "請用白話介紹最新一期的財報數字：規模（營收）、賺錢的能力（三種利潤率）、現金流與股利（表上有才講）。這張表沒有比較，不要說成長或衰退。"
    prompt = (f"讀者設定：\n{profile.style_guide()}\n\n這是 {r['ticker']} 的財報數字（{r['title']}，由程式從 SEC 計算）：\n\n"
              f"{r['md']}\n\n{task}\n{EXPLAIN_RULES}")
    return generate_verified(llm, "你是財報解讀助理，只解釋提供的表格，不使用你自己記得的任何數字。", prompt, {},
                             max_rounds, checker=make_checker(r))


FRAG_CSS = """<style>
.fa-cmp{font-size:15px;line-height:1.6}.fa-cmp .tw{overflow-x:auto}
.fa-cmp table{border-collapse:collapse;width:100%;margin:6px 0 10px}
.fa-cmp th,.fa-cmp td{padding:7px 10px;border-bottom:1px solid rgba(127,127,127,.25);text-align:left;white-space:nowrap}
.fa-cmp th{font-size:13px;opacity:.75;font-weight:600}.fa-cmp .n{text-align:right;font-variant-numeric:tabular-nums}
.fa-cmp .up{color:#0E8A6F;font-weight:700}.fa-cmp .dn{color:#C2412D;font-weight:700}
.fa-cmp .flag{background:rgba(234,179,8,.16);border-radius:8px;padding:6px 10px;margin:6px 0;font-size:14px}
.fa-cmp .src{font-size:12px;opacity:.7}.fa-cmp h4{margin:14px 0 4px}.fa-cmp ul{margin:4px 0;padding-left:1.2em}
.fa-cmp .disc{font-size:12px;opacity:.7;margin-top:6px}
</style>"""


def to_fragment(r: Dict, explanation: str = "") -> str:
    """給 Gradio 介面用的 HTML 片段（表格數字靠右、增減上色、免責聲明獨立一行）。"""
    yoy = r["mode"] in ("yoy", "pick")
    cg = r.get("years_apart", 0) > 1

    def cls(v):
        return "up" if v.startswith("+") else "dn" if v.startswith("-") else ""
    if yoy:
        pa, pb = _heads(r)
        head = (f"<tr><th>項目</th><th>單位</th><th class=n style='text-align:right'>{pa}<br>至 {r['prior_end']}</th>"
                f"<th class=n style='text-align:right'>{pb}<br>至 {r['latest_end']}</th><th class=n style='text-align:right'>變化</th>"
                + (f"<th class=n style='text-align:right'>年均<br>（{r['years_apart']} 年）</th>" if cg else "") + "</tr>")
        rows = "".join(f"<tr><td>{html.escape(x['name'])}</td><td>{x['unit']}</td><td class=n style='text-align:right'>{x['prior_s']}</td>"
                       f"<td class=n style='text-align:right'>{x['latest_s']}</td><td class='n {cls(x['chg_s'])}' style='text-align:right'>{html.escape(x['chg_s'])}</td>"
                       + (f"<td class='n {cls(x.get('cagr_s', '—'))}' style='text-align:right'>{x.get('cagr_s', '—')}</td>" if cg else "") + "</tr>"
                       for x in r["rows"])
    else:
        pb = f"最新 {r['latest_label']}" if r["period"] == "year" else "最新一季"
        head = f"<tr><th>項目</th><th>單位</th><th class=n style='text-align:right'>{pb}<br>{r['latest_start']} 至 {r['latest_end']}</th></tr>"
        rows = "".join(f"<tr><td>{html.escape(x['name'])}</td><td>{x['unit']}</td><td class=n style='text-align:right'>{x['latest_s']}</td></tr>" for x in r["rows"])
    flags = "".join(f"<div class=flag>⚠️ {html.escape(f)}</div>" for f in r["flags"])
    lines = [l.strip() for l in explanation.split("\n") if l.strip()]
    disc = [l for l in lines if l.startswith("（以上")]
    pts = "".join(f"<li>{html.escape(l.lstrip('- ').strip())}</li>" for l in lines if not l.startswith("（以上"))
    exp = (f"<h4>白話解讀</h4><ul>{pts}</ul>" + "".join(f"<div class=disc>{html.escape(d)}</div>" for d in disc)) if lines else ""
    return (f"{FRAG_CSS}<div class=fa-cmp><div class=tw><table>{head}{rows}</table></div>{flags}"
            f"<div class=src>資料：SEC XBRL companyfacts。數字、增減與利潤率皆由程式計算，未經 AI。</div>{exp}</div>")


def to_html(r: Dict, explanation: str = "") -> str:
    yoy = r["mode"] in ("yoy", "pick")
    cg = r.get("years_apart", 0) > 1

    def cls(v):
        return "up" if v.startswith("+") else "dn" if v.startswith("-") else ""
    if yoy:
        pa, pb = _heads(r)
        head = (f"<tr><th>項目</th><th>單位</th><th>{pa}</th><th>{pb}</th><th>變化</th>"
                + (f"<th>年均（{r['years_apart']} 年）</th>" if cg else "") + "</tr>")
        rows = "".join(f"<tr><td>{html.escape(x['name'])}</td><td>{html.escape(x['unit'])}</td><td class=n>{x['prior_s']}</td>"
                       f"<td class=n>{x['latest_s']}</td><td class='n {cls(x['chg_s'])}'>{html.escape(x['chg_s'])}</td>"
                       + (f"<td class='n {cls(x.get('cagr_s', '—'))}'>{x.get('cagr_s', '—')}</td>" if cg else "") + "</tr>"
                       for x in r["rows"])
        meta = f"{pb}（至 {r['latest_end']}） vs {pa}（至 {r['prior_end']}）"
    else:
        head = "<tr><th>項目</th><th>單位</th><th>最新</th></tr>"
        rows = "".join(f"<tr><td>{html.escape(x['name'])}</td><td>{html.escape(x['unit'])}</td><td class=n>{x['latest_s']}</td></tr>"
                       for x in r["rows"])
        meta = f"最新 {r['latest_label']}（{r['latest_start']} 至 {r['latest_end']}）"
    flags = "".join(f"<p class=flag>⚠️ {html.escape(f)}</p>" for f in r["flags"])
    lines = [l.strip() for l in explanation.split("\n") if l.strip()]
    exp = "".join(f"<li>{html.escape(l.lstrip('- ').strip())}</li>" for l in lines if not l.startswith("（以上"))
    return f"""<!doctype html><html lang="zh-Hant"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{r['ticker']} 財報比較</title><style>
:root{{--bg:#F3F5F4;--paper:#fff;--ink:#16211E;--muted:#5A6A66;--line:#D6DEDB;--accent:#0A6B5C;--up:#0A6B5C;--dn:#B3402F;--fbg:#FFF4D6;--fink:#6B4E00}}
@media (prefers-color-scheme:dark){{:root{{--bg:#0C1311;--paper:#151E1B;--ink:#E6EEEB;--muted:#9DB0AA;--line:#27352F;--accent:#4FD1B8;--up:#4FD1B8;--dn:#FF9684;--fbg:#3A2D12;--fink:#F2D28A;color-scheme:dark}}}}
body{{margin:0;background:var(--bg);color:var(--ink);font:16px/1.7 "Noto Sans TC","PingFang TC","Microsoft JhengHei",system-ui,sans-serif;padding:28px max(16px,env(safe-area-inset-left))}}
main{{max-width:760px;margin:0 auto;background:var(--paper);border:1px solid var(--line);border-radius:14px;padding:24px 26px}}
.k{{font:700 12px system-ui;letter-spacing:.08em;color:var(--accent)}}h1{{margin:4px 0}}.meta,.note{{color:var(--muted);font-size:13px}}
.tw{{overflow-x:auto}}table{{border-collapse:collapse;width:100%;font-size:15px;margin-top:12px}}th,td{{padding:7px 10px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
th{{color:var(--muted);font-weight:600;font-size:13px}}.n{{text-align:right;font-variant-numeric:tabular-nums}}.up{{color:var(--up);font-weight:700}}.dn{{color:var(--dn);font-weight:700}}
@media (max-width:520px){{th:nth-child(2),td:nth-child(2){{display:none}}th,td{{padding:6px 7px}}main{{padding:18px 14px}}}}
.flag{{background:var(--fbg);color:var(--fink);border-radius:8px;padding:6px 10px;font-size:14px}}h2{{font-size:18px;margin:22px 0 6px}}</style></head><body><main>
<div class=k>{html.escape(r['title'])} · SEC XBRL</div><h1>{r['ticker']}</h1>
<div class=meta>{html.escape(meta)}</div>
<div class=tw><table>{head}{rows}</table></div>{flags}
{'<h2>白話解讀</h2><ul>' + exp + '</ul>' if exp else ''}
<p class=note>表格數字直接來自 SEC 的 XBRL 資料，增減與利潤率由程式計算；白話解讀由 AI 撰寫，其中每個數字都經程式核對必須出現在表上。不是投資建議。</p>
</main></body></html>"""
