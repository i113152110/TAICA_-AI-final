"""
app.py — Gradio 介面（Colab 裡用 share=True 就能給別人試用）

  from fin_assistant.app import build_ui, launch
  launch(build_ui(assistant), share=True)

介面重點：讓「驗證」看得見。
  • 每個回答上方都有驗證標章：幾個數字對上原文、第 1 輪擋下幾個問題、修了幾輪
  • 更新財報時即時顯示每一步（含「檢查 → 交回 AI 修正 → 再檢查」）
"""
from __future__ import annotations

import html
import inspect
import threading
import time
import traceback

import gradio as gr

import wiki_lint as WL

from . import compare as CMP
from . import edgar
from .profile import FOCUS_OPTIONS, LEVELS

CODE_NAME = {"A-NUM": "數字對不上原文", "A-QUOTE": "引文不在原文裡", "A-NOEVID": "數字沒附出處", "A-ADVICE": "出現買賣建議",
             "A-TABLE": "數字不在表上", "A-SRC": "來源不存在", "A-CALC": "算式錯誤"}
EXAMPLES = ["KO 這一季的成長是靠漲價還是賣得更多？", "WMT 第四季營收和電商各成長多少？", "price/mix 是什麼？為什麼會是負的？",
            "PG 為什麼說北美銷量下滑和基期有關？", "NVDA 的毛利率是多少？"]

THEME = gr.themes.Soft(primary_hue="teal", secondary_hue="emerald", neutral_hue="slate")
CSS = """
.gradio-container{font-family:"Noto Sans TC","PingFang TC","Microsoft JhengHei",system-ui,sans-serif}
.fa-head h1{margin-bottom:2px}
.fa-badges{display:flex;flex-wrap:wrap;gap:8px;margin:2px 0 6px}
footer{opacity:.6}
"""
_BLOCKS_TAKES_THEME = "theme" in inspect.signature(gr.Blocks.__init__).parameters  # Gradio 4/5 在建構子；6 移到 launch()


def _pill(text: str, kind: str = "ok") -> str:
    color = {"ok": ("rgba(16,150,120,.14)", "#0E7A63"), "fix": ("rgba(59,130,246,.13)", "#2457B8"),
             "warn": ("rgba(234,179,8,.18)", "#8A6100"), "bad": ("rgba(220,60,40,.13)", "#B3402F")}[kind]
    return (f'<span style="display:inline-block;padding:4px 12px;border-radius:999px;background:{color[0]};color:{color[1]};'
            f'font-weight:600;font-size:14px;line-height:1.5">{html.escape(text)}</span>')


def verify_badges(rounds, dropped=0, numbers_word="對上 SEC 原文", gap: str = "") -> str:
    """把檢查紀錄變成看得見的標章。"""
    if gap:
        return f'<div class="fa-badges">{_pill("🔎 Wiki 裡沒有這部分的資料，所以沒有讓 AI 作答（避免亂編）", "warn")}</div>'
    if not rounds:
        return ""
    first, final = rounds[0], rounds[-1]
    pills = []
    n, nok = final.get("numbers", 0), final.get("numbers_ok", 0)
    q, qok = final.get("quotes", 0), final.get("quotes_ok", 0)
    if final.get("errors", 0) == 0:
        pills.append(_pill(f"✅ {nok}/{n} 個數字{numbers_word}" if n else "✅ 這個回答沒有用到數字", "ok"))
        if q:
            pills.append(_pill(f"✅ {qok}/{q} 段英文原文逐字比對通過", "ok"))
    else:
        pills.append(_pill(f"⚠️ 仍有 {final['errors']} 個問題", "bad"))
    if first.get("errors", 0):
        fixes = len([x for x in rounds if x["round"] != "drop"]) - 1
        why = "、".join(CODE_NAME.get(c, c) for c in first.get("codes", []))
        pills.append(_pill(f"🛡️ 第 1 版被擋下 {first['errors']} 個問題（{why}），AI 修正 {fixes} 次後通過", "fix"))
    else:
        pills.append(_pill("🛡️ 第 1 版就通過程式檢查", "fix"))
    if dropped:
        pills.append(_pill(f"✂️ 刪掉 {dropped} 句無法驗證的內容", "warn"))
    return f'<div class="fa-badges">{"".join(pills)}</div>'


def build_ui(a):
    P = a.profile

    def profile_md():
        weak = "、".join(a.profile.weak_names(5)) or "（還沒有，做幾題測驗就會出現）"
        return (f"**{a.profile.name}**｜程度：{a.profile.level}｜關注：{'、'.join(a.profile.watchlist)}｜"
                f"在意：{'、'.join(a.profile.focus)}｜常搞錯：{weak}｜已問 {len(a.profile.questions)} 題、測驗 {len(a.profile.quiz_log)} 題")

    def save_profile(name, level, watch, focus):
        a.profile.name = name.strip() or "我"
        a.profile.level = level
        a.profile.watchlist = [t.strip().upper() for t in watch.replace("，", ",").split(",") if t.strip()]
        a.profile.focus = list(focus) or ["成長拆解"]
        a.save()
        up = gr.update(choices=a.profile.watchlist)
        return profile_md(), up, up, up, up

    # ---------------------------------------------------------------- 問財報
    def do_ask(q):
        if not q.strip():
            return "", "請輸入問題", ""
        try:
            r = a.ask(q)
        except Exception as e:  # noqa: BLE001
            return _pill(f"錯誤：{e}", "bad"), "", ""
        badges = verify_badges(r.get("rounds", []), len(r.get("dropped", [])), gap=r.get("gap", ""))
        detail = ""
        if r.get("rounds"):
            detail = "\n".join(f"- 第 {x['round']} 版：{x['errors']} 個問題 " + "、".join(CODE_NAME.get(c, c) for c in x["codes"])
                               for x in r["rounds"])
        if r.get("pages"):
            detail += "\n\n用到的 Wiki 頁面：" + "、".join(f"`{p}`" for p in r["pages"])
        for d in r.get("dropped", []):
            detail += f"\n\n被刪掉的句子：{d['text'][:120]}（{CODE_NAME.get(d['code'], d['code'])}）"
        return badges, r["answer_md"], detail

    # ---------------------------------------------------------------- 更新財報（即時顯示）
    FORMS = {"最新一季財報新聞稿（8-K）": "8-K", "最新季報（10-Q）": "10-Q", "最新年報（10-K）": "10-K"}

    def do_update(tk, form_label):
        form = FORMS.get(form_label, form_label)
        logs, box = [], {}

        def work():
            try:
                box["r"] = a.update_company(tk, form, progress=logs.append)
            except Exception as e:  # noqa: BLE001
                box["e"] = e
                box["tb"] = traceback.format_exc(limit=2)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        shown = -1
        while t.is_alive():
            time.sleep(0.4)
            if len(logs) != shown:
                shown = len(logs)
                yield "", "\n".join(logs) + "\n…"
        if "e" in box:
            yield _pill(f"錯誤：{box['e']}", "bad"), "\n".join(logs + ["", str(box["e"]), box.get("tb", "")])
            return
        r = box["r"]
        if r.get("skipped"):
            yield _pill("這份財報已經在 Wiki 裡了", "ok"), "\n".join(logs)
            return
        seq = " → ".join(str(x["errors"]) for x in r.get("rounds", []))
        if r.get("error"):
            msg = "AI 額度用完或暫時連不上，請稍後再試" if "429" in r["error"] or "RESOURCE_EXHAUSTED" in r["error"] else r["error"][:80]
            yield f'<div class="fa-badges">{_pill(f"✗ 中途出錯，已還原、Wiki 維持原狀：{msg}", "bad")}</div>', "\n".join(logs)
            return
        if r.get("passed"):
            b = _pill(f"✅ 已寫進 Wiki：每輪錯誤數 {seq}", "ok")
            if r["rounds"] and r["rounds"][0]["errors"]:
                b += " " + _pill(f"🛡️ AI 第 1 版有 {r['rounds'][0]['errors']} 個錯誤，自動修正後通過", "fix")
        else:
            b = _pill(f"✗ 修不好，已整筆退回，Wiki 維持原狀（每輪錯誤數 {seq}）", "bad")
        logs.append("")
        logs.append(f"LLM 呼叫 {r.get('llm_calls', 0)} 次，耗時 {r.get('seconds', 0)} 秒")
        yield f'<div class="fa-badges">{b}</div>', "\n".join(logs)

    # ---------------------------------------------------------------- 財報比較
    PERIODS = {"會計年度（年報）": "year", "單季（季報）": "quarter"}
    MODES = {"只看最新一期": "latest", "最新一期 vs 一年前同期": "yoy", "最新年度 vs 自選年份": "pick"}
    YEARS = [str(y) for y in range(time.localtime().tm_year - 1, 2009, -1)]

    def do_compare(tk, per, mode, yr):
        try:
            m = MODES[mode]
            r = a.compare(tk, PERIODS[per], m, vs_year=int(yr) if m == "pick" else None)
        except Exception as e:  # noqa: BLE001
            return _pill(f"錯誤：{e}", "bad"), "", None
        badges = verify_badges(r["rounds"], len(r["dropped"]), numbers_word="都在表上（不是 AI 自己算的）")
        return badges, CMP.to_fragment(r, r["explanation"]), r["path"]

    # ---------------------------------------------------------------- 年報對照（即時顯示）
    def do_reports(tk, yr):
        logs, box = [], {}

        def work():
            try:
                box["r"] = a.compare_reports(tk, int(yr), progress=logs.append)
            except Exception as e:  # noqa: BLE001
                box["e"] = e
                box["tb"] = traceback.format_exc(limit=2)
        t = threading.Thread(target=work, daemon=True)
        t.start()
        shown = -1
        while t.is_alive():
            time.sleep(0.4)
            if len(logs) != shown:
                shown = len(logs)
                yield "", "\n".join(logs) + "\n…", "", "", ""
        if "e" in box:
            yield _pill(f"錯誤：{box['e']}", "bad"), "\n".join(logs + ["", str(box["e"]), box.get("tb", "")]), "", "", ""
            return
        r = box["r"]
        n, t2 = r.get("numbers"), r.get("text")
        nb = verify_badges(n["rounds"], len(n["dropped"]), numbers_word="都在表上（不是 AI 自己算的）") if n else ""
        tb = verify_badges(t2["rounds"], len(t2["dropped"])) if t2 else ""
        ok = [f"最新年報 {'✅' if r['ingest']['latest'].get('passed') else '✗'}", f"FY{r['year']} 年報 {'✅' if r['ingest']['old'].get('passed') else '✗'}"]
        head = f'<div class="fa-badges">{_pill("讀進 Wiki：" + "　".join(ok), "ok" if all("✅" in x for x in ok) else "warn")}</div>'
        yield (head, "\n".join(logs), nb + (CMP.to_fragment(n, n["explanation"]) if n else ""),
               tb, (t2["md"] if t2 else "（沒有產生說法對照：有一份年報沒有成功寫進 Wiki）"))

    # ---------------------------------------------------------------- 摘要
    def do_brief(tk, use_xbrl):
        try:
            xb = edgar.revenue_facts(edgar.ticker_to_cik(tk)) if use_xbrl else None
        except Exception as e:  # noqa: BLE001
            xb = None
            print("XBRL 失敗：", e)
        r = a.brief(tk, xb)
        return verify_badges(r.get("rounds", [])), r["md"], r.get("path")

    # ---------------------------------------------------------------- 測驗
    def do_quiz():
        try:
            q = a.new_quiz()
        except Exception as e:  # noqa: BLE001
            return None, f"出題失敗：{e}", gr.update(choices=[], value=None), ""
        return q, f"**概念：{q['concept_name']}**\n\n{q['question']}", gr.update(choices=q["options"], value=None), ""

    def do_grade(q, choice):
        if not q or choice is None:
            return "請先出題並選一個答案", profile_md()
        r = a.grade(q, q["options"].index(choice))
        head = "✅ 答對了" if r["correct"] else f"❌ 答錯了，正確答案是：{r['answer']}（已記進「常搞錯的概念」）"
        return f"**{head}**\n\n{r['explanation_md']}", profile_md()

    def wiki_status():
        s = WL.run(quiet=True)["summary"]
        cos = a.wiki_companies()
        lines = [f"- **{c}**：" + "、".join(f"{fm.get('period', '')} {fm.get('kind', '')}" for fm in v) for c, v in sorted(cos.items())]
        return (f"Wiki 檢查：{'✅ 通過' if s['passed'] else '❌ 未通過'}｜來源 {s['sources']} 份｜證據 {s['evidence_verified']}/{s['evidence_total']}"
                f" 逐字比對通過｜數字 {s['numbers_checked']} 個｜錯誤 {s['errors']}\n\n" + "\n".join(lines))

    first = (P.watchlist or [None])[0]
    kw = {"title": "個人化英文財報助理"}
    if _BLOCKS_TAKES_THEME:
        kw.update(theme=THEME, css=CSS)
    with gr.Blocks(**kw) as ui:
        gr.Markdown("# 個人化英文財報助理\n直接讀 SEC 第一手英文財報，用你看得懂的方式解釋。**AI 負責寫，程式負責驗**：每個數字都附原文、逐字核對；只解讀財報，不給投資建議。",
                    elem_classes="fa-head")
        status = gr.Markdown(profile_md())
        with gr.Tab("問財報"):
            q = gr.Textbox(label="問題", placeholder="例如：KO 這季成長是靠漲價還是賣更多？")
            gr.Examples(EXAMPLES, inputs=q, label="範例問題（點一下就會填入）")
            ask_btn = gr.Button("問", variant="primary")
            a_badge = gr.HTML()
            ans = gr.Markdown()
            with gr.Accordion("檢查細節：每一版被擋下什麼", open=False):
                chk = gr.Markdown()
            ask_btn.click(do_ask, q, [a_badge, ans, chk])
            q.submit(do_ask, q, [a_badge, ans, chk])
        with gr.Tab("財報比較"):
            gr.Markdown("數字由程式從 SEC 抓取並計算，AI 只負責白話解釋（解釋裡的數字必須出現在表上）。")
            with gr.Row():
                ctk = gr.Dropdown(P.watchlist, value=first, label="公司代號", allow_custom_value=True)
                cper = gr.Radio(list(PERIODS), value="會計年度（年報）", label="期間")
                cmode = gr.Radio(list(MODES), value="最新一期 vs 一年前同期", label="範圍")
                cyr = gr.Dropdown(YEARS, value=YEARS[4] if len(YEARS) > 4 else YEARS[-1], label="自選年份（只用於「最新年度 vs 自選年份」）")
            c_btn = gr.Button("比較", variant="primary")
            c_badge = gr.HTML()
            c_out = gr.HTML()
            c_file = gr.File(label="下載 HTML")
            c_btn.click(do_compare, [ctk, cper, cmode, cyr], [c_badge, c_out, c_file])
        with gr.Tab("年報對照"):
            gr.Markdown("**最新年報 vs 你選的任一年**：兩份年報都讀進 Wiki → 程式比較兩年的數字（含年均成長）→ "
                        "AI 對照兩年管理層的說法，每句附兩年的英文原文、由程式逐字核對。約需 10 次 AI 呼叫。")
            with gr.Row():
                rtk = gr.Dropdown(P.watchlist, value=first, label="公司代號", allow_custom_value=True)
                ryr = gr.Dropdown(YEARS, value=YEARS[4] if len(YEARS) > 4 else YEARS[-1], label="要和哪一年的年報比（會計年度結束的年份）")
            r_btn = gr.Button("讀兩份年報並對照", variant="primary")
            r_badge = gr.HTML()
            with gr.Accordion("執行過程（即時）", open=True):
                r_log = gr.Textbox(show_label=False, lines=12)
            gr.Markdown("### 數字對照")
            r_num = gr.HTML()
            gr.Markdown("### 說法對照")
            r_tbadge = gr.HTML()
            r_text = gr.Markdown()
            r_btn.click(do_reports, [rtk, ryr], [r_badge, r_log, r_num, r_tbadge, r_text])
        with gr.Tab("更新財報"):
            gr.Markdown("從 SEC EDGAR 抓最新財報 → AI 先討論、再寫進 Wiki → **程式檢查，不通過就把錯誤交回 AI 修正**（最多 3 輪），修不好就整筆退回。")
            with gr.Row():
                tk = gr.Dropdown(P.watchlist, value=first, label="公司代號", allow_custom_value=True)
                form = gr.Radio(list(FORMS), value="最新一季財報新聞稿（8-K）", label="要抓哪一種財報")
            up_btn = gr.Button("抓取並整理", variant="primary")
            up_badge = gr.HTML()
            up_log = gr.Textbox(label="執行過程（即時）", lines=14)
            up_btn.click(do_update, [tk, form], [up_badge, up_log])
        with gr.Tab("我的摘要"):
            with gr.Row():
                btk = gr.Dropdown(P.watchlist, value=first, label="公司代號", allow_custom_value=True)
                xb = gr.Checkbox(value=True, label="附上 SEC XBRL 季度營收（不經 AI）")
            b_btn = gr.Button("產生摘要", variant="primary")
            b_badge = gr.HTML()
            b_md = gr.Markdown()
            b_file = gr.File(label="下載 HTML 摘要")
            b_btn.click(do_brief, [btk, xb], [b_badge, b_md, b_file])
        with gr.Tab("小測驗"):
            qs = gr.State(None)
            qz_btn = gr.Button("出一題（優先考你常錯的概念）")
            qz_md = gr.Markdown()
            qz_opt = gr.Radio([], label="選項")
            qz_go = gr.Button("交卷", variant="primary")
            qz_res = gr.Markdown()
            qz_btn.click(do_quiz, None, [qs, qz_md, qz_opt, qz_res])
            qz_go.click(do_grade, [qs, qz_opt], [qz_res, status])
        with gr.Tab("我的設定"):
            nm = gr.Textbox(P.name, label="名字")
            lv = gr.Radio(list(LEVELS), value=P.level, label="程度（決定解釋的深度）")
            wl = gr.Textbox(", ".join(P.watchlist), label="關注的公司（逗號分隔，例如 KO, WMT, COST）")
            fc = gr.CheckboxGroup(list(FOCUS_OPTIONS), value=P.focus, label="最在意的面向（決定回答的順序）")
            sv = gr.Button("儲存", variant="primary")
            sv.click(save_profile, [nm, lv, wl, fc], [status, tk, btk, ctk, rtk])
        with gr.Tab("Wiki 狀態"):
            ws = gr.Button("重新檢查 Wiki")
            wmd = gr.Markdown()
            ws.click(wiki_status, None, wmd)
    ui._fa_launch = {} if _BLOCKS_TAKES_THEME else {"theme": THEME, "css": CSS}
    return ui


def launch(ui, **kw):
    """相容 Gradio 4/5/6 的啟動方式（6 版把 theme / css 移到 launch）。"""
    return ui.launch(**{**getattr(ui, "_fa_launch", {}), **kw})
