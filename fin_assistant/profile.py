"""
profile.py — 使用者檔案（個人化的來源）

存在使用者自己的 Google Drive（不在 repo 裡、不推上 GitHub）。
個人化只改變「怎麼講」：深度、順序、要不要解釋術語、要多提醒哪些概念；
不改變「事實」：數字與引文一律來自 Wiki，並經程式檢查。
"""
from __future__ import annotations

import json
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Dict, List

LEVELS = ("新手", "進階")
FOCUS_OPTIONS = ("成長拆解", "獲利與成本", "管理層指引", "股利與回購", "風險")

# 概念頁 slug → 中文名（測驗與弱點追蹤用）
CONCEPTS = {
    "organic-growth": "有機成長", "volume": "銷量", "price": "價格", "mix": "組合",
    "reporting-conventions": "各家報法不同", "timing-and-base-effects": "單季雜訊與基期",
    "value-and-affordability": "價值導向", "cost-and-productivity": "成本與生產力",
    "retail-business-mix": "零售商的事業組合", "guidance": "管理層指引",
}


@dataclass
class Profile:
    name: str = "我"
    level: str = "新手"
    watchlist: List[str] = field(default_factory=lambda: ["KO", "WMT"])
    focus: List[str] = field(default_factory=lambda: ["成長拆解", "管理層指引"])
    weak: Dict[str, int] = field(default_factory=dict)       # 概念 slug → 答錯次數
    quiz_log: List[Dict] = field(default_factory=list)
    questions: List[Dict] = field(default_factory=list)      # 問過的問題（只存問題與時間）

    # ---------------------------------------------------------------- 存取
    @classmethod
    def load(cls, path: str) -> "Profile":
        p = Path(path)
        if p.exists():
            d = json.loads(p.read_text(encoding="utf-8"))
            return cls(**{k: v for k, v in d.items() if k in cls.__dataclass_fields__})
        return cls()

    def save(self, path: str) -> None:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(asdict(self), ensure_ascii=False, indent=1), encoding="utf-8")

    # ---------------------------------------------------------------- 學習紀錄
    def record_quiz(self, concept: str, correct: bool, question: str) -> None:
        if not correct:
            self.weak[concept] = self.weak.get(concept, 0) + 1
        elif self.weak.get(concept):
            self.weak[concept] = max(0, self.weak[concept] - 1)
            if not self.weak[concept]:
                del self.weak[concept]
        self.quiz_log.append({"time": time.strftime("%Y-%m-%d %H:%M"), "concept": concept, "correct": correct, "q": question[:80]})

    def record_question(self, q: str) -> None:
        self.questions.append({"time": time.strftime("%Y-%m-%d %H:%M"), "q": q[:200]})
        self.questions = self.questions[-200:]

    def weak_names(self, top: int = 3) -> List[str]:
        return [CONCEPTS.get(k, k) for k, _ in sorted(self.weak.items(), key=lambda kv: -kv[1])[:top]]

    # ---------------------------------------------------------------- 給 LLM 的說明
    def style_guide(self) -> str:
        if self.level == "新手":
            style = ("讀者是新手：第一句先用白話講結論；第一次出現的術語（organic、price/mix、basis point）要用一句話解釋；"
                     "每句話短；整段不超過 8 行；不要用沒解釋過的英文縮寫。")
        else:
            style = ("讀者是進階：直接給拆解（volume / price / mix / 匯率）；可以用術語；"
                     "主動指出報法差異、基期效應與單季雜訊；整段不超過 10 行。")
        focus = "、".join(self.focus) or "成長拆解"
        weak = self.weak_names()
        extra = f"讀者常搞錯：{'、'.join(weak)}；答案碰到這些概念時，多加一句提醒。" if weak else ""
        return f"{style}\n讀者最在意：{focus}（依這個順序安排重點）。\n{extra}".strip()
