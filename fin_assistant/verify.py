"""
verify.py — 檢查 LLM 寫出來的「答案 / 摘要」（不是 Wiki 頁面；頁面用 wiki_lint）

規則和 Wiki 一致，因為答案也是「中文主張 + 英文原文」：
  A-QUOTE   引文在原始文件裡找不到（逐字比對，允許用 ... 接兩段）
  A-SRC     引用的來源 id 不存在
  A-NOEVID  句子有數字，卻沒有附引文
  A-NUM     句子裡的數字不在同一行的引文裡
  A-CALC    <!--calc--> 算式不成立或運算元不在引文裡
  A-ADVICE  出現買賣建議（本助理只解釋財報，不給投資建議）

generate_verified()：LLM 寫 → 檢查 → 把錯誤清單交回 LLM 改 → 再檢查（最多 N 輪）
                     → 還是不過，就把有問題的句子刪掉（最後防線），並記錄下來。
"""
from __future__ import annotations

import math
import re
from typing import Dict, List, Tuple

import wiki_lint as WL

ADVICE_RE = re.compile(r"(建議|應該|可以考慮|值得)(買進|買入|賣出|加碼|減碼|出場|進場|投資|布局)|目標價|強力買進|逢低|停損")


def load_registry() -> Dict[str, Dict]:
    return WL.load_sources(WL.Issues())


def check_text(text: str, registry: Dict[str, Dict]) -> Tuple[List[Dict], Dict]:
    issues: List[Dict] = []
    stats = {"lines": 0, "quotes": 0, "quotes_ok": 0, "numbers": 0, "numbers_ok": 0}
    for ln, raw in enumerate(text.split("\n"), 1):
        s = raw.strip()
        if not s or s.startswith("#") or s.startswith("```"):
            continue
        stats["lines"] += 1
        if ADVICE_RE.search(s):
            issues.append({"code": "A-ADVICE", "line": ln, "text": s, "msg": "出現買賣建議；只能解釋財報，不能建議買賣"})
        evs = WL.EVID_RE.findall(s)
        qnums = set()
        for sid, q in evs:
            stats["quotes"] += 1
            src = registry.get(sid)
            if not src:
                issues.append({"code": "A-SRC", "line": ln, "text": s, "msg": f"來源 id「{sid}」不存在"})
                continue
            pos, ok = 0, True
            for part in [x.strip() for x in re.split(r"\.\.\.|…", q) if x.strip()]:
                i = src["text"].find(WL.norm(part), pos)
                if i < 0:
                    ok = False
                    issues.append({"code": "A-QUOTE", "line": ln, "text": s, "msg": f"在 {sid} 原文找不到：「{part[:60]}」"})
                    break
                pos = i + len(WL.norm(part))
            if ok:
                stats["quotes_ok"] += 1
                qnums |= WL.numbers_in_quote(q)
        calc_ok = set()
        for expr in WL.CALC_RE.findall(s):
            try:
                lhs, rhs = expr.split("=")
                if abs(WL.safe_eval(lhs) - float(rhs)) > 1e-6:
                    raise ValueError("不成立")
                bad = [m.group(0) for m in WL.NUM_RE.finditer(lhs)
                       if (v := WL.to_float(m.group(0))) is not None and v not in qnums
                       and not (v > 0 and abs(math.log10(v) - round(math.log10(v))) < 1e-9)]
                if bad:
                    raise ValueError(f"運算元 {','.join(bad)} 不在引文中")
                calc_ok.add(abs(float(rhs)))
            except Exception as e:  # noqa: BLE001
                issues.append({"code": "A-CALC", "line": ln, "text": s, "msg": f"算式 {expr}：{e}"})
        nums = WL.numbers_in_claim(s)
        if not nums:
            continue
        stats["numbers"] += len(nums)
        if not evs:
            issues.append({"code": "A-NOEVID", "line": ln, "text": s,
                           "msg": f"有數字（{', '.join(t for t, _ in nums)}）卻沒有附原文引文"})
            continue
        for tok, v in nums:
            if v in qnums or abs(v) in calc_ok:
                stats["numbers_ok"] += 1
            else:
                issues.append({"code": "A-NUM", "line": ln, "text": s, "msg": f"數字 {tok} 不在這一行的引文裡"})
    return issues, stats


def drop_lines(text: str, issues: List[Dict]) -> str:
    bad = {i["line"] for i in issues}
    return "\n".join(l for k, l in enumerate(text.split("\n"), 1) if k not in bad)


def clean_llm(text: str) -> str:
    t = text.strip()
    t = re.sub(r"^```[a-zA-Z]*\n|\n```$", "", t).strip()
    return t


def format_issues(issues: List[Dict]) -> str:
    return "\n".join(f"- 第 {i['line']} 行 [{i['code']}] {i['msg']}\n  原句：{i['text'][:160]}" for i in issues)


REPAIR_RULES = """修正規則：
- 引文必須從「可用證據」逐字複製（包含標點），不能改寫、不能翻譯、不能自己湊。
- 句子裡的每個數字都必須原樣出現在同一行的引文裡；做不到就刪掉那個數字，改用文字描述（例如「小幅成長」）。
- 沒有引文的解釋句不能有阿拉伯數字。
- 不可以出現任何買賣建議。
- 只輸出修正後的完整內容，不要解釋你改了什麼。"""


def generate_verified(llm, system: str, prompt: str, registry: Dict[str, Dict], max_rounds: int = 2,
                      checker=None) -> Dict:
    """checker(text) -> (issues, stats)；預設是「引文 + 數字溯源」檢查。"""
    checker = checker or (lambda t: check_text(t, registry))
    text = clean_llm(llm.complete(prompt, system))
    rounds = []
    for r in range(max_rounds + 1):
        issues, stats = checker(text)
        rounds.append({"round": r + 1, "errors": len(issues), "codes": sorted({i["code"] for i in issues}), **stats})
        if not issues or r == max_rounds:
            break
        fix = (f"{prompt}\n\n=== 你上一次的輸出 ===\n{text}\n\n=== 程式檢查發現的問題 ===\n{format_issues(issues)}\n\n{REPAIR_RULES}")
        text = clean_llm(llm.complete(fix, system))
    dropped: List[Dict] = []
    passed = not issues
    if issues:
        dropped = issues
        text = drop_lines(text, issues)
        issues2, stats = checker(text)
        rounds.append({"round": "drop", "errors": len(issues2), "codes": sorted({i["code"] for i in issues2}), **stats})
        passed = not issues2
    return {"text": text, "rounds": rounds, "dropped": dropped, "stats": stats, "passed": passed,
            "first_round_errors": rounds[0]["errors"]}


def render_markdown(text: str) -> str:
    """把 {{id: "quote"}} 換成讀者看得懂的格式：句子 + 下方原文。"""
    out = []
    for line in text.split("\n"):
        evs = WL.EVID_RE.findall(line)
        claim = WL.CALC_RE.sub("", WL.EVID_RE.sub("", line)).rstrip()
        if claim.strip().startswith("（以上"):
            claim = "\n<sub>" + claim.strip() + "</sub>"   # 免責聲明獨立一段，不要黏在上一條重點後面
        out.append(claim)
        for sid, q in evs:
            ind = "    " if claim.lstrip().startswith(("- ", "* ")) else ""
            out.append(f"\n{ind}> *“{q}”*  — `{sid}`\n")
    return "\n".join(out)
