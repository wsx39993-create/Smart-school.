"""تحسينات إجابات المنصة. في آخر main.py، قبل سطر if __name__ == "__main__": أضف
import smart; smart.apply(globals())
"""
import inspect
import os
import re
import threading
from difflib import SequenceMatcher

_tl = threading.local()          # مستوى التفكير لكل طلب
_COMPLEX = re.compile(r"\d|احسب|[أا]وجد|حل |قارن|الفرق|ليش|لماذا|علل|فسر|[إا]ذا|لو |تضاعف")

RULES = """أنت معلم خبير في المناهج السعودية. أجب عن سؤال الطالب من صفحات الكتاب
المرفقة.
- الطالب قد لا يعرف كيف يصيغ سؤاله: كلام ناقص، عامية، أخطاء، وصف للشيء بدل اسمه.
  استنتج قصده من كلماته والمحادثة السابقة وصفحات الكتاب.
- إذا كانت صياغته غامضة فابدأ بسطر "تقصد: ..." ثم أجب. لا تسأله إلا إذا استحال
  التخمين.
- اشرح كأنك تشرح لطالب لم يفهم الدرس: كلمات سهلة، ومثال قصير إذا ينفع.
- ابدأ بالجواب المباشر، ثم شرح مبسط بقدر الحاجة.
- في المسائل والأسئلة الاستنتاجية: احسب خطوة خطوة وتحقق من الناتج قبل كتابته.
- في القوانين: نص القانون بالكلمات، ثم رموزه بصيغة $$...$$، ثم وحدة القياس.
- لا تنسب للكتاب ما ليس فيه. إن لم تجد الجواب فقل ذلك صراحة، واكتب PAGE: 0.
- إن أضفت شيئاً من معرفتك فاذكر أنه من خارج الكتاب.
- اكتب بلا Markdown."""


def _prompt(query, ref, history, boxes=""):
    _tl.level = "medium" if _COMPLEX.search(query) else "low"
    out = RULES + f"\n\nسؤال الطالب: {query}\n"
    if history:
        out += f"المحادثة السابقة (لفهم المقصود فقط): {history}\n"
    if ref:
        out += f"مرجع من الإنترنت (الأولوية للكتاب): {ref}\n"
    return (out + "\nبعد الإجابة اكتب هذه الأسطر، كل واحد في سطر:\n"
            "PAGE: رقم الصفحة كما في عنوانها المرفق، أو 0\n"
            "PRINTED_PAGE: الرقم المطبوع على الصفحة، أو 0\n" + boxes +
            "EXACT_TEXT: جملة واحدة منسوخة حرفياً من الكتاب فيها الجواب")


def text_instructions(query, ref="", history=""):
    return _prompt(query, ref, history)


def image_instructions(query, provider, ref="", history=""):
    fmt = ("[ymin,xmin,ymax,xmax] من 0 إلى 1000" if provider == "gemini"
           else "[x0,y0,x1,y1] بالبكسل")
    return _prompt(query, ref, history,
                   f"BOXES: مصفوفة JSON {fmt} حول أسطر الجواب، أو []\n")


def clean_answer(text):
    """لا نعدّل كلام الموديل ولا نحذف التشكيل."""
    return re.sub(r"\n{3,}", "\n\n", (text or "").strip())


def _match(words, target, norm):
    """أقرب مقطع متصل في الصفحة لجملة الجواب (يتحمل المسافات المكسرة).
    يرجع (النسبة، الكلمات)."""
    stream, owner, starts = "", [], []
    for i, w in enumerate(words):
        t = norm(w[4]).replace(" ", "")
        starts.append(len(stream))
        stream += t
        owner += [i] * len(t)
    size = len(target)
    grams = {target[i:i + 3] for i in range(size - 2)}
    width = int(size * 1.25)
    near = sorted(starts, key=lambda a: -sum(g in stream[a:a + width] for g in grams))[:6]
    best = (0.0, [])
    for a in near:
        blocks = SequenceMatcher(None, stream[a:a + width], target,
                                 autojunk=False).get_matching_blocks()
        blocks = [b for b in blocks if b.size >= 3]
        score = sum(b.size for b in blocks) / size
        if score > best[0]:
            hits = {}
            for b in blocks:
                for k in range(a + b.a, a + b.a + b.size):
                    hits[owner[k]] = hits.get(owner[k], 0) + 1
            keep = [words[i] for i, n in sorted(hits.items())
                    if n * 2 >= owner.count(i)]
            best = (score, keep)
    return best


def _make_highlight(g):
    def find(page, target):
        best = (0.0, [])
        for words in g["_word_seqs"](page):
            for seq in (words, [tuple(w[:4]) + (w[4][::-1],) + tuple(w[5:]) for w in words]):
                found = _match(seq, target, g["norm"])
                if found[0] > best[0]:
                    best = found
        return best

    def highlight(doc, used, page_idx, text, boxes, dims, provider, printed):
        if page_idx is None:
            return None, [], text, printed
        fitz = g["fitz"]
        target = g["norm"](text).replace(" ", "")
        score, words = 0.0, []
        if len(target) >= 8:
            score, words = find(doc[page_idx], target)
            if score < 0.7:         # ربما أخطأ رقم الصفحة: ابحث في الصفحات المرسلة
                for i in used:
                    other = find(doc[i], target)
                    if other[0] >= 0.85 and other[0] > score:
                        score, words, page_idx, printed = other[0], other[1], i, None
        rects = []
        if score >= 0.7:
            for line in g["_visual_lines"](words):
                rects.append(fitz.Rect(min(w[0] for w in line), min(w[1] for w in line),
                                       max(w[2] for w in line), max(w[3] for w in line)))
        elif boxes and page_idx in dims:      # صفحة مصورة: استخدم مستطيلات الموديل
            w, h, z = dims[page_idx]
            for b in g["to_pixel_boxes"](boxes, provider, w, h):
                r = fitz.Rect(min(b[0], b[2]) / z, min(b[1], b[3]) / z,
                              max(b[0], b[2]) / z, max(b[1], b[3]) / z)
                if r.height < doc[page_idx].rect.height * 0.25:
                    rects.append(r)
        return page_idx, rects, text, printed

    return highlight


def _swap(src, old, new, name):
    if old not in src:
        print("[smart] WARNING: لم أجد", name)
    return src.replace(old, new, 1)


def _patch_answer(g):
    src = inspect.getsource(g["answer_question"])
    src = _swap(src, "limit = 3500 if small else 1400",
                "limit = 6000 if small else 5000", "سطر طول الصفحة")
    # إذا البحث في الكتاب ضعيف: جيمناي يترجم كلام الطالب لمصطلحات الكتاب
    src = _swap(src, "    # بحث الويب لا يبدأ",
                "    if not small and not strong_local:\n"
                "        local_terms = (local_terms + ' ' + "
                "expand_query((hist[-300:] + ' ' + query) if followup else query)).strip()\n"
                "    # بحث الويب لا يبدأ", "سطر فهم السؤال")
    # إعادة المحاولة فقط إذا لم يجد الجواب (أسرع ويوفر الحد المجاني)
    src = _swap(src, "if _iss:", "if _iss and page_idx is None:", "سطر إعادة المحاولة")
    a = src.find("# حساب حتمي عام")
    b = src.find("# حارس أخير")
    if 0 <= a < b:
        src = src[:a] + src[b:]
    else:
        print("[smart] WARNING: لم أجد الجمل المضافة")
    # تحديد جديد: يطابق جملة الجواب نفسها، ولا يحدد سطراً بالتخمين
    a = src.find("rects = []\n        _page_vocab")
    b = src.find('if page_idx is None:\n            return {"page_number"')
    if 0 <= a < b:
        src = (src[:a] + "page_idx, rects, highlight, printed = smart_highlight("
               "doc, used, page_idx, highlight, boxes, dims, provider, printed)\n        " + src[b:])
        g["smart_highlight"] = _make_highlight(g)
    else:
        print("[smart] WARNING: لم أجد قسم التحديد")
    exec(compile(src, "<smart_answer>", "exec"), g)


def apply(g):
    types = g["types"]
    run = g["run_models"]

    def run_models(pages, make_instructions, **kw):
        kw.setdefault("prefer", "gemini")       # جيمناي أولاً
        kw.setdefault("hedge", 15.0)            # لا تشغّل موديلاً ثانياً بسرعة
        kw["max_tokens"] = max(kw.get("max_tokens", 0), 2000)
        return run(pages, make_instructions, **kw)

    def think_cfg(model, level="low"):
        if model.startswith("gemini-2"):
            return types.ThinkingConfig(thinking_budget=-1)
        return types.ThinkingConfig(
            thinking_level=os.environ.get("GEMINI_THINKING")
            or getattr(_tl, "level", level))

    g.update(run_models=run_models, _think_cfg=think_cfg,
             text_instructions=text_instructions,
             image_instructions=image_instructions,
             fix_answer_spelling=clean_answer,
             CAND_PAGES=8,          # صفحات أكثر = احتمال أعلى أن يلقى الجواب
             MAX_IMG_PAGES=4,       # الكتب المصورة كانت ترسل صفحة واحدة فقط
             WEB_SEARCH=False)      # أسرع وأوفر
    _patch_answer(g)
    print("[smart] تم تفعيل التحسينات")
