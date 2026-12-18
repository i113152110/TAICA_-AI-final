"""
llm.py — 一個介面接三家 LLM（OpenAI / Gemini / Claude），外加磁碟快取與離線測試用的假模型。

    llm = make_llm("gemini", model="gemini-2.5-flash", api_key=..., cache_dir=".../llm_cache")
    text = llm.complete(system="...", prompt="...")

快取：同一組 (provider, model, system, prompt) 只會真的呼叫一次，結果存成 JSON。
這讓實驗可以重現（報告裡的數字重跑也一樣），也省 API 費用。
"""
from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path
from typing import Callable, Optional

DEFAULT_MODELS = {
    # 模型名稱會隨時間更新；若出現 model not found，請到各家文件換成目前可用的名稱。
    "openai": "gpt-4.1-mini",
    "gemini": "gemini-3.8-flash",
    "anthropic": "claude-haiku-5-5",
}


class LLM:
    def __init__(self, provider: str, model: str, call: Callable[[str, str], str],
                 cache_dir: Optional[str] = None, temperature: float = 0.0):
        self.provider, self.model, self._call, self.temperature = provider, model, call, temperature
        self.cache = Path(cache_dir) if cache_dir else None
        if self.cache:
            self.cache.mkdir(parents=True, exist_ok=True)
        self.calls = 0       # 真的打 API 的次數
        self.cache_hits = 0

    def complete(self, prompt: str, system: str = "") -> str:
        key = hashlib.sha256(json.dumps([self.provider, self.model, system, prompt], ensure_ascii=False).encode()).hexdigest()[:24]
        f = self.cache / f"{key}.json" if self.cache else None
        if f and f.exists():
            self.cache_hits += 1
            return json.loads(f.read_text(encoding="utf-8"))["text"]
        last = None
        waits = (5, 15, 30, 60)  # 429（額度／速率限制）或暫時性錯誤：等一下再試，最多約 2 分鐘
        for attempt in range(len(waits) + 1):
            try:
                text = self._call(system, prompt)
                if not text.strip():
                    # 空回應通常是「思考用光了輸出額度」或被安全機制擋下；當成暫時性錯誤重試，
                    # 不要讓空字串變成一個沒有內容的 Wiki 頁面。
                    raise RuntimeError("模型回傳空白內容（可能是輸出長度不足或被安全機制擋下）")
                break
            except Exception as e:  # noqa: BLE001
                last = e
                if attempt < len(waits):
                    time.sleep(waits[attempt])
        else:
            raise RuntimeError(f"LLM 呼叫失敗：{last}")
        self.calls += 1
        if f:
            f.write_text(json.dumps({"provider": self.provider, "model": self.model, "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                                     "system": system, "prompt": prompt, "text": text}, ensure_ascii=False), encoding="utf-8")
        return text


def make_llm(provider: str, api_key: str = "", model: str = "", cache_dir: Optional[str] = None,
             temperature: float = 0.0, max_tokens: int = 4096) -> LLM:
    provider = provider.lower()
    model = model or DEFAULT_MODELS.get(provider, "")
    if provider == "openai":
        from openai import OpenAI
        client = OpenAI(api_key=api_key)

        def call(system, prompt):
            r = client.chat.completions.create(model=model, temperature=temperature, max_tokens=max_tokens,
                                               messages=[{"role": "system", "content": system}, {"role": "user", "content": prompt}])
            return r.choices[0].message.content or ""
    elif provider == "gemini":
        from google import genai
        from google.genai import types
        client = genai.Client(api_key=api_key)

        def call(system, prompt):
            # Gemini 3.x 會忽略 temperature；思考也會用掉輸出額度，所以不限制 max_output_tokens（用官方預設）。
            # 可重現性改由本檔的磁碟快取保證。
            r = client.models.generate_content(model=model, contents=prompt, config=types.GenerateContentConfig(
                system_instruction=system or None))
            return r.text or ""
    elif provider in ("anthropic", "claude"):
        import anthropic
        client = anthropic.Anthropic(api_key=api_key)
        provider = "anthropic"

        def call(system, prompt):
            r = client.messages.create(model=model, max_tokens=max_tokens, temperature=temperature, system=system,
                                       messages=[{"role": "user", "content": prompt}])
            return "".join(b.text for b in r.content if getattr(b, "type", "") == "text")
    else:
        raise ValueError("provider 必須是 openai / gemini / anthropic")
    return LLM(provider, model, call, cache_dir, temperature)


def make_mock(responder: Callable[[str, str], str]) -> LLM:
    """離線測試用：responder(system, prompt) -> text。"""
    return LLM("mock", "mock", responder, None)
