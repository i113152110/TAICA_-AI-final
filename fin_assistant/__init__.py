"""個人化英文財報助理（期末專案）——建立在 HW3 的檢索與 HW10 的 LLM Wiki 之上。"""
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))  # 讓 wiki_lint / wiki_query / rag_query 可以被 import
