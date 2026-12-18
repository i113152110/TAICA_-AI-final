"""
edgar.py — 從 SEC EDGAR 抓第一手財報（免費、官方、英文原文）

  ticker_to_cik("KO")                      → 21344
  list_filings(cik)                        → 最近的申報清單（form, 日期, 主文件）
  latest_earnings_release(cik)             → 最近一次 8-K Item 2.02 的新聞稿（Exhibit 99.1）
  latest_periodic(cik, "10-Q" | "10-K")    → 最近一份季報 / 年報主文件
  revenue_facts(cik)                       → XBRL 結構化的季度營收（用來交叉核對）

SEC 規定每個請求都要帶 User-Agent（姓名 + email），且每秒不超過 10 次。
"""
from __future__ import annotations

import datetime as dt
import json
import re
import time
import urllib.request
from dataclasses import dataclass
from typing import Dict, List, Optional

USER_AGENT = ""  # 由 notebook 設定，例如 "Wang Xiaoming student@example.edu.tw"
_last = [0.0]
_cache: Dict[str, bytes] = {}


def _get(url: str) -> bytes:
    if not USER_AGENT or "@" not in USER_AGENT:
        raise RuntimeError("請先設定 edgar.USER_AGENT = '你的名字 你的email'（SEC 規定）")
    if url in _cache:
        return _cache[url]
    wait = 0.15 - (time.time() - _last[0])
    if wait > 0:
        time.sleep(wait)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept-Encoding": "identity"})
    with urllib.request.urlopen(req, timeout=60) as r:
        data = r.read()
    _last[0] = time.time()
    _cache[url] = data
    return data


def get_json(url: str) -> Dict:
    return json.loads(_get(url).decode("utf-8"))


# ----------------------------------------------------------------------------- 公司與申報
def ticker_to_cik(ticker: str) -> int:
    data = get_json("https://www.sec.gov/files/company_tickers.json")
    for row in data.values():
        if row["ticker"].upper() == ticker.upper():
            return int(row["cik_str"])
    raise KeyError(f"找不到 ticker {ticker}")


@dataclass
class Filing:
    ticker: str
    cik: int
    form: str
    accession: str
    filing_date: str
    report_date: str
    primary_doc: str
    items: str = ""

    @property
    def folder(self) -> str:
        return f"https://www.sec.gov/Archives/edgar/data/{self.cik}/{self.accession.replace('-', '')}"

    @property
    def primary_url(self) -> str:
        return f"{self.folder}/{self.primary_doc}"


def _rows(r: Dict, cik: int, ticker: str, forms) -> List[Filing]:
    n = len(r["form"])
    out = []
    for i, form in enumerate(r["form"]):
        if form not in forms:
            continue
        out.append(Filing(ticker, cik, form, r["accessionNumber"][i], r["filingDate"][i],
                          (r.get("reportDate") or [""] * n)[i] or "", r["primaryDocument"][i],
                          (r.get("items") or [""] * n)[i] or ""))
    return out


def list_filings(cik: int, ticker: str = "", forms=("10-K", "10-Q", "8-K")) -> List[Filing]:
    """最近的申報（SEC 這份清單至少涵蓋一年、或最近 1,000 筆）。"""
    sub = get_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    return _rows(sub["filings"]["recent"], cik, ticker or (sub.get("tickers") or [""])[0], forms)


def iter_all_filings(cik: int, ticker: str = "", forms=("10-K",)):
    """由新到舊列出所有申報：先看 recent，不夠再讀 filings.files 列出的續頁（較舊的申報在那裡）。"""
    sub = get_json(f"https://data.sec.gov/submissions/CIK{cik:010d}.json")
    tk = ticker or (sub.get("tickers") or [""])[0]
    yield from _rows(sub["filings"]["recent"], cik, tk, forms)
    for page in sub["filings"].get("files", []):
        yield from _rows(get_json(f"https://data.sec.gov/submissions/{page['name']}"), cik, tk, forms)


def annual_report_for_year(cik: int, year: int, ticker: str = "") -> Dict:
    """找『會計年度在 year 結束』的那一份年報（10-K）。例如 PG 的 FY2020 結束於 2020-06-30。"""
    for f in iter_all_filings(cik, ticker, ("10-K",)):
        if (f.report_date or "")[:4] == str(year):
            return {"filing": f, "url": f.primary_url, "doc": f.primary_doc}
    raise LookupError(f"找不到 {ticker or cik} 會計年度 {year} 的年報（10-K）")


def pick_exhibit_99(names: List[str]) -> Optional[str]:
    """從申報資料夾的檔名中挑出 Exhibit 99.1（新聞稿）。各家命名不一，所以先找 99，再退一步找
    檔名含 press / release / earnings 的檔案（例如 a8-kpressrelease.htm）。"""
    docs = [n for n in names if n.lower().endswith((".htm", ".html", ".txt"))]
    cands = [n for n in docs if re.search(r"ex[-_]?99|exhibit[-_]?99|dex99", n, re.I)]
    if not cands:
        cands = [n for n in docs if re.search(r"press|release|earnings|results", n, re.I)
                 and not re.search(r"^0*\d+[-_]?8[-_]?k\.htm|8k\.htm$", n, re.I)]
    if not cands:
        return None
    cands.sort(key=lambda n: (0 if re.search(r"99[-_.]?1(?!\d)", n) else 1, len(n)))
    return cands[0]


def latest_earnings_release(cik: int, ticker: str = "") -> Dict:
    for f in list_filings(cik, ticker, forms=("8-K",)):
        if "2.02" not in f.items:
            continue
        idx = get_json(f"{f.folder}/index.json")
        name = pick_exhibit_99([x["name"] for x in idx["directory"]["item"]])
        if name:
            return {"filing": f, "url": f"{f.folder}/{name}", "doc": name}
    raise LookupError("最近的 8-K 裡沒有找到財報新聞稿（Item 2.02 + Exhibit 99）")


def latest_periodic(cik: int, form: str = "10-Q", ticker: str = "") -> Dict:
    for f in list_filings(cik, ticker, forms=(form,)):
        return {"filing": f, "url": f.primary_url, "doc": f.primary_doc}
    raise LookupError(f"沒有找到 {form}")


# ----------------------------------------------------------------------------- 期間標籤
def period_label(form: str, report_date: str, filing_date: str) -> str:
    """10-K → FY2025；10-Q → 期末所在的曆年季度 Q3_2025；
    8-K 新聞稿沒有期末日 → 用申報日前一個曆年季度（新聞稿通常在季末後 3–6 週發布）。
    注意：PG、WMT 等公司的會計年度與曆年不同，這裡一律用『曆年季度』標示期末，頁面會寫明期末日。"""
    if form == "10-K":
        return f"FY{(report_date or filing_date)[:4]}"
    d = dt.date.fromisoformat((report_date if form == "10-Q" and report_date else filing_date)[:10])
    if form != "10-Q":
        # 新聞稿：取「申報日往前 10 天」之前最近的一個曆年季末（新聞稿不會在季末後 10 天內就發）
        ref = d - dt.timedelta(days=10)
        ends = [dt.date(y, m, dd) for y in (ref.year - 1, ref.year) for m, dd in ((3, 31), (6, 30), (9, 30), (12, 31))]
        d = max(e for e in ends if e <= ref)
    return f"Q{(d.month - 1) // 3 + 1}_{d.year}"


# ----------------------------------------------------------------------------- HTML → 文字
def html_to_text(raw: bytes) -> str:
    from bs4 import BeautifulSoup
    soup = BeautifulSoup(raw, "html.parser")
    for t in soup(["script", "style", "head"]):
        t.decompose()
    for t in soup.find_all(re.compile(r"^ix:header$", re.I)):
        t.decompose()
    for t in soup.find_all(style=re.compile(r"display:\s*none", re.I)):
        t.decompose()
    for tr in soup.find_all("tr"):
        cells = [c.get_text(" ", strip=True) for c in tr.find_all(["td", "th"])]
        cells = [c for c in cells if c and c not in ("$", "%", ")")]
        tr.replace_with(soup.new_string("\n" + " | ".join(cells) + "\n"))
    for br in soup.find_all("br"):
        br.replace_with("\n")
    for blk in soup.find_all(["p", "div", "li", "h1", "h2", "h3", "h4", "h5", "h6", "table"]):
        blk.insert_after("\n")
    text = soup.get_text("")
    text = text.replace("\xa0", " ")
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n\s*\n+", "\n\n", text)
    return text.strip()


# ----------------------------------------------------------------------------- XBRL 交叉核對
REVENUE_TAGS = ("Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "SalesRevenueNet",
                "RevenueFromContractWithCustomerIncludingAssessedTax")


def revenue_facts(cik: int, n: int = 8) -> List[Dict]:
    """XBRL 申報的季度營收（約三個月的期間），最新在前。"""
    facts = get_json(f"https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json")["facts"].get("us-gaap", {})
    best: Dict[str, Dict] = {}
    for tag in REVENUE_TAGS:
        for x in facts.get(tag, {}).get("units", {}).get("USD", []):
            if not x.get("start"):
                continue
            days = (dt.date.fromisoformat(x["end"]) - dt.date.fromisoformat(x["start"])).days
            if not 80 <= days <= 100:
                continue
            k = x["end"]
            if k not in best or x.get("filed", "") > best[k].get("filed", ""):
                best[k] = {"end": x["end"], "start": x["start"], "usd": x["val"], "tag": tag, "form": x.get("form"), "filed": x.get("filed")}
    rows = sorted(best.values(), key=lambda r: r["end"], reverse=True)[: n + 4]
    by_end = {r["end"]: r for r in rows}
    for r in rows:  # 去年同期成長率（以 XBRL 數字自行計算）
        y = dt.date.fromisoformat(r["end"])
        prev = next((v for e, v in by_end.items() if abs((dt.date.fromisoformat(e) - (y - dt.timedelta(days=365))).days) <= 7), None)
        r["yoy_pct"] = round((r["usd"] / prev["usd"] - 1) * 100, 1) if prev else None
    return rows[:n]
