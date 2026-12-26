import persist
try:
    import control
except ImportError:
    pass
import io
import os
import re
import json
import math
import time
import base64
import hashlib
import hmac
import tempfile
import threading
import unicodedata
import uuid
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
from typing import List
from urllib.parse import quote

import fitz  # PyMuPDF
import anthropic
from google import genai
from google.genai import types
from fastapi import FastAPI, Query, UploadFile, File, Form, Request
from fastapi.responses import HTMLResponse, JSONResponse, FileResponse
from fastapi.middleware.cors import CORSMiddleware

# ═════════════════════════ الإعدادات ═════════════════════════
ANTHROPIC_API_KEY = (os.environ.get("ANTHROPIC_API_KEY") or "").strip() or None
GEMINI_API_KEY = (os.environ.get("GEMINI_API_KEY") or "").strip() or None

client = (anthropic.Anthropic(api_key=ANTHROPIC_API_KEY, timeout=60.0, max_retries=0)
          if ANTHROPIC_API_KEY else None)
gemini_client = (genai.Client(api_key=GEMINI_API_KEY, http_options=types.HttpOptions(timeout=60000))
                 if GEMINI_API_KEY else None)

CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "claude-haiku-5-5")
CLAUDE_FALLBACKS = [m.strip() for m in os.environ.get("CLAUDE_FALLBACK", "claude-sonnet-5-5,claude-sonnet-4-6").split(",")
                    if m.strip() and m.strip() != CLAUDE_MODEL]
GEMINI_MODELS = [m.strip() for m in
                 os.environ.get("GEMINI_MODELS", "gemini-3.8-flash,gemini-3.6-flash,gemini-3.1-pro-preview").split(",") if m.strip()]
GEMINI_MODELS_FROM_ENV = bool((os.environ.get("GEMINI_MODELS") or "").strip())

ADMIN_KEY = (os.environ.get("ADMIN_KEY") or "").strip() or None

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
# على Render ضع Persistent Disk واضبط BOOKS_DIR=/var/data/books حتى لا تضيع الكتب عند إعادة التشغيل
BOOKS_DIR = os.environ.get("BOOKS_DIR", os.path.join(BASE_DIR, "books"))
CACHE_DIR = os.path.join(BOOKS_DIR, ".cache")
UPLOAD_DIR = os.path.join(tempfile.gettempdir(), "smart_uploads")
for _d in (BOOKS_DIR, CACHE_DIR, UPLOAD_DIR):
    os.makedirs(_d, exist_ok=True)

MAX_UPLOAD = 500 * 1024 * 1024   # 500 ميجابايت
ANALYSIS_DPI = 100
OCR_DPI = 110
DISPLAY_DPI = 110
HEDGE_SECONDS = float(os.environ.get("HEDGE_SECONDS", "3.5"))              # إذا تأخر الموديل الأول أكثر من هذا يبدأ الثاني بالتوازي (أسرع نتيجة تفوز)؛ 2.5ث توازن بين السرعة وعدم مضاعفة التكلفة
WEB_SEARCH = os.environ.get("WEB_SEARCH", "1") == "1"   # بحث قوقل/الإنترنت للتحقق قبل الإجابة (اضبطه 0 لإيقافه)
WEB_TIMEOUT = float(os.environ.get("WEB_TIMEOUT", "2.5"))   # أقصى انتظار لبحث الويب؛ لا ننتظره أصلاً إذا وُجدت صفحة قوية محلياً (انظر answer_question)
CAND_PAGES = 4                   # أقوى 4 صفحات مرشحة فقط: مدخلات أقل = رد أسرع وأرخص، والترتيب المحلي+المرادفات يجعلها كافية عادة
MAX_IMG_PAGES = 1                # أقصى صفحات تُرسل كصور في الكتب الكبيرة
SMALL_DOC = 8                    # ملف بهذا الحجم أو أقل: يقرأ الموديل كل صفحاته مباشرة
TEXT_PAGES = 3                   # عدد الصفحات المرسلة للموديل في الكتب النصية
IEN_URL = "https://ien.edu.sa"
EIN_SEARCH = "https://www.youtube.com/results?search_query="

ALIASES = {}

app = FastAPI(title="Smart Curriculum Educational Platform")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET", "POST"], allow_headers=["*"])


class ApiError(Exception):
    def __init__(self, msg, status=400, retry=False, detail=None):
        super().__init__(msg)
        self.msg, self.status, self.retry, self.detail = msg, status, retry, detail


class AIUnavailable(ApiError):
    def __init__(self, msg, status=503, retry=True, detail=None):
        super().__init__(msg, status, retry, detail)


# ═════════════════════════ حماية من الاستهلاك الزائد ═════════════════════════
_RATE = {}
_RATE_LOCK = threading.Lock()


def client_ip(request: Request):
    fwd = request.headers.get("x-forwarded-for", "")
    return (fwd.split(",")[0].strip() or (request.client.host if request.client else "?"))


def rate_ok(request: Request, bucket: str, limit: int, window: int = 60):
    now = time.time()
    k = (client_ip(request), bucket)
    with _RATE_LOCK:
        hits = [t for t in _RATE.get(k, []) if now - t < window]
        if len(hits) >= limit:
            _RATE[k] = hits
            return False
        hits.append(now)
        _RATE[k] = hits
        if len(_RATE) > 5000:
            for kk in list(_RATE)[:2000]:
                _RATE.pop(kk, None)
    return True


def too_many():
    msg = "طلبات كثيرة خلال وقت قصير. انتظر دقيقة ثم أعد المحاولة."
    return JSONResponse(status_code=429, content={"error": msg, "error_ar": msg, "retry": True})


# ═════════════════════════ كتالوج المواد ═════════════════════════
# كود الكتاب = {حرف المرحلة}{الصف}_t{الفصل}_{المادة}   مثال: p3_t1_math -> p3_t1_math.pdf
# والمحلول: p3_t1_math_solved.pdf       (قائمة كل الأسماء المطلوبة: /api/missing)
STAGES = [
    {"id": "primary", "key": "p", "years": 6, "ar": "المرحلة الابتدائية", "en": "Primary school"},
    {"id": "intermediate", "key": "m", "years": 3, "ar": "المرحلة المتوسطة", "en": "Middle school"},
    {"id": "secondary", "key": "s", "years": 3, "ar": "المرحلة الثانوية (نظام المسارات)", "en": "High school (Tracks)"},
]
ORD_AR = ["الأول", "الثاني", "الثالث", "الرابع", "الخامس", "السادس"]
TERMS = [(1, "الفصل الدراسي الأول", "First semester"), (2, "الفصل الدراسي الثاني", "Second semester")]


def year_names(sk, y):
    if sk == "p":
        return f"الصف {ORD_AR[y - 1]} الابتدائي", f"Grade {y} (Primary)"
    if sk == "m":
        return f"الصف {ORD_AR[y - 1]} المتوسط", f"Grade {y} (Middle)"
    return ({1: "الأول الثانوي (السنة المشتركة)", 2: "الثاني الثانوي", 3: "الثالث الثانوي"}[y],
            {1: "Year 1 (Common)", 2: "Year 2", 3: "Year 3"}[y])


# الثانوية (المسار العام): الفصل الأول لكل سنة مبني على الخطة المعلنة. الفصل الثاني للسنة الثانية والثالثة
# غير مؤكد، عدّله من /admin (تعديل مواد الفصل) بدون لمس الكود.
SEC = {
    (1, 1): [("islamic", "القرآن الكريم والتفسير", "Quran & Tafseer"),
             ("kafaayat", "الكفايات اللغوية 1-1", "Language Competencies 1-1"),
             ("english", "اللغة الإنجليزية 1-1", "English 1-1"),
             ("math", "الرياضيات 1-1", "Mathematics 1-1"),
             ("tech", "التقنية الرقمية 1-1", "Digital Technology 1-1"),
             ("bio", "الأحياء 1", "Biology 1"),
             ("chem", "الكيمياء 1", "Chemistry 1"),
             ("critical", "التفكير الناقد", "Critical Thinking"),
             ("health", "التربية الصحية والبدنية 1", "Health & Physical Education 1")],
    (1, 2): [("islamic", "الحديث", "Hadith"),
             ("kafaayat", "الكفايات اللغوية 1-2", "Language Competencies 1-2"),
             ("english", "اللغة الإنجليزية 1-2", "English 1-2"),
             ("math", "الرياضيات 1-2", "Mathematics 1-2"),
             ("physics", "الفيزياء 1", "Physics 1"),
             ("env", "علم البيئة 1", "Environmental Science 1"),
             ("social", "الدراسات الاجتماعية 1", "Social Studies 1"),
             ("health", "التربية الصحية والبدنية 2", "Health & Physical Education 2")],
    (2, 1): [("kafaayat", "الكفايات اللغوية 2-1", "Language Competencies 2-1"),
             ("english", "اللغة الإنجليزية 2-1", "English 2-1"),
             ("math", "الرياضيات 2-1", "Mathematics 2-1"),
             ("physics", "الفيزياء 2", "Physics 2"),
             ("chem", "الكيمياء 2", "Chemistry 2"),
             ("bio", "الأحياء 2", "Biology 2"),
             ("history", "التاريخ", "History")],
    (2, 2): [("kafaayat", "الكفايات اللغوية 2-2", "Language Competencies 2-2"),
             ("english", "اللغة الإنجليزية 2-2", "English 2-2"),
             ("math", "الرياضيات 2-2", "Mathematics 2-2")],
    (3, 1): [("math", "الرياضيات 3-1", "Mathematics 3-1"),
             ("english", "اللغة الإنجليزية 3-1", "English 3-1"),
             ("physics", "الفيزياء 3", "Physics 3"),
             ("chem", "الكيمياء 3", "Chemistry 3"),
             ("earth", "علوم الأرض والفضاء", "Earth & Space Science"),
             ("tech", "التقنية الرقمية 3", "Digital Technology 3"),
             ("health", "اللياقة الصحية والبدنية", "Health & Fitness"),
             ("research", "البحث ومصادر المعلومات", "Research & Information Sources"),
             ("elective", "المجال الاختياري", "Elective Field")],
    (3, 2): [("math", "الرياضيات 3-2", "Mathematics 3-2"),
             ("english", "اللغة الإنجليزية 3-2", "English 3-2"),
             ("elective", "المجال الاختياري", "Elective Field")],
}

_GROUP_RE = re.compile(r"^[pms][1-6]_t[12]$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9\-]+$")  # بدون شرطة سفلية حتى لا يتعارض مع صيغة الكود


def _catalog_override():
    try:
        with open(os.path.join(BOOKS_DIR, "catalog.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def subjects_for(sk, year, term, override=None):
    ov = (override if override is not None else _catalog_override()).get(f"{sk}{year}_t{term}")
    if ov:
        return [tuple(x) for x in ov]
    if sk == "p":
        s = [("quran", "القرآن الكريم", "Holy Quran"),
             ("islamic", "الدراسات الإسلامية", "Islamic Studies"),
             ("lugati", "اللغة العربية (لغتي)", "Arabic Language (Lughati)"),
             ("math", "الرياضيات", "Mathematics"),
             ("science", "العلوم", "Science"),
             ("english", "اللغة الإنجليزية", "English Language")]
        if year >= 4:
            s += [("social", "الدراسات الاجتماعية", "Social Studies"),
                  ("digital", "المهارات الرقمية", "Digital Skills")]
        s += [("art", "التربية الفنية", "Art Education"),
              ("pep", "التربية البدنية والدفاع عن النفس", "Physical Education & Self-Defense"),
              ("life", "المهارات الحياتية والأسرية", "Life & Family Skills")]
        return s
    if sk == "m":
        s = [("quran", "القرآن الكريم", "Holy Quran"),
             ("islamic", "الدراسات الإسلامية", "Islamic Studies"),
             ("arabic", "اللغة العربية (لغتي الخالدة)", "Arabic Language"),
             ("social", "الدراسات الاجتماعية", "Social Studies"),
             ("math", "الرياضيات", "Mathematics"),
             ("science", "العلوم", "Science"),
             ("english", "اللغة الإنجليزية", "English Language"),
             ("digital", "المهارات الرقمية", "Digital Skills")]
        if year == 3:
            s.append(("critical", "التفكير الناقد", "Critical Thinking"))
        s += [("pe", "التربية البدنية", "Physical Education"),
              ("art", "التربية الفنية", "Art Education"),
              ("life", "المهارات الحياتية والأسرية", "Life & Family Skills")]
        return s
    return SEC.get((year, term), [])


_CODE_RE = re.compile(r"^[A-Za-z0-9_\-]+$")


def book_path(code, solved=False):
    if not _CODE_RE.match(code or ""):
        return None
    real = ALIASES.get(code, code)
    path = os.path.join(BOOKS_DIR, f"{real}{'_solved' if solved else ''}.pdf")
    return path if os.path.exists(path) else None


def load_links():
    try:
        with open(os.path.join(BOOKS_DIR, "links.json"), encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _write_json(name, data):
    p = os.path.join(BOOKS_DIR, name)
    with open(p + ".tmp", "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=1)
    os.replace(p + ".tmp", p)


def save_links(d):
    _write_json("links.json", d)


def build_catalog():
    links, ov = load_links(), _catalog_override()
    stages = []
    for st in STAGES:
        years = []
        for y in range(1, st["years"] + 1):
            yar, yen = year_names(st["key"], y)
            terms = []
            for tn, tar, ten in TERMS:
                subs = []
                for slug, sar, sen in subjects_for(st["key"], y, tn, ov):
                    code = f"{st['key']}{y}_t{tn}_{slug}"
                    lk = links.get(code, {})
                    video = lk.get("video") or (EIN_SEARCH + quote(f"عين دروس {sar} {yar} {tar}"))
                    subs.append({"code": code, "ar": sar, "en": sen,
                                 "pdf": book_path(code) is not None, "solved": book_path(code, True) is not None,
                                 "pdf_url": lk.get("pdf"), "solved_url": lk.get("solved"), "video": video})
                terms.append({"n": tn, "ar": tar, "en": ten, "subjects": subs})
            years.append({"n": y, "ar": yar, "en": yen, "terms": terms})
        stages.append({"id": st["id"], "ar": st["ar"], "en": st["en"], "years": years})
    return {"stages": stages, "ien": IEN_URL}


def all_codes():
    ov = _catalog_override()
    return {f"{st['key']}{y}_t{tn}_{slug}"
            for st in STAGES for y in range(1, st["years"] + 1) for tn, _, _ in TERMS
            for slug, _, _ in subjects_for(st["key"], y, tn, ov)}


# ═════════════════════════ دروس المادة وشرح عين ═════════════════════════
# كل مادة لها قائمة دروس: من lessons.json (تعديل لوحة الإدارة) أو قائمة مدمجة
# أو فهرس الكتاب المرفوع نفسه. الضغط على الدرس يحوّل لبحثه داخل قناة عين.
LESSONS_SEED = {
    "s2_t1_physics": [
        "1-1 حركة الكواكب والجاذبية", "1-2 استخدام قانون الجذب الكوني",
        "2-1 وصف الحركة الدورانية", "2-2 ديناميكا الحركة الدورانية", "2-3 الاتزان",
        "3-1 الدفع والزخم", "3-2 حفظ الزخم",
        "4-1 الطاقة والشغل", "4-2 الآلات",
        "5-1 الأشكال المتعددة للطاقة", "5-2 حفظ الطاقة",
        "6-1 درجة الحرارة والطاقة الحرارية", "6-2 تغيرات حالة المادة وقوانين الديناميكا الحرارية",
    ],
    "s2_t1_chem": [
        "1-1 الضوء وطاقة الكم", "1-2 نظرية الكم والذرة", "1-3 التوزيع الإلكتروني",
        "2-1 تطور الجدول الدوري الحديث", "2-2 تصنيف العناصر", "2-3 تدرج خواص العناصر",
        "3-1 تكون الأيون", "3-2 الروابط الأيونية والمركبات الأيونية",
        "3-3 صيغ المركبات الأيونية وأسماؤها", "3-4 الروابط الفلزية وخواص الفلزات",
        "4-1 الرابطة التساهمية", "4-2 تسمية الجزيئات", "4-3 التراكيب الجزيئية",
        "4-4 أشكال الجزيئات", "4-5 الكهروسالبية والقطبية",
        "5-1 الصيغة الأولية والصيغة الجزيئية", "5-2 صيغ الأملاح المائية",
        "5-3 المقصود بالحسابات الكيميائية", "5-4 حسابات المعادلات الكيميائية",
        "5-5 المادة المحددة للتفاعل", "5-6 نسبة المردود المئوية",
        "6-1 الغازات", "6-2 قوى التجاذب", "6-3 المواد السائلة والمواد الصلبة",
        "6-4 تغيرات الحالة الفيزيائية",
        "7-1 قوانين الغازات", "7-2 قانون الغاز المثالي", "7-3 الحسابات المتعلقة بالغازات",
    ],
    "s2_t1_bio": [
        "1-1 خصائص شوكيات الجلد", "1-2 اللافقاريات الحبلية",
        "2-1 الأسماك", "2-2 البرمائيات",
        "3-1 الزواحف", "3-2 الطيور",
        "4-1 خصائص الثدييات", "4-2 تنوع الثدييات",
        "5-1 النباتات اللاوعائية", "5-2 النباتات الوعائية اللابذرية", "5-3 النباتات الوعائية البذرية",
        "6-1 خلايا النبات وأنسجته", "6-2 هرمونات النباتات واستجاباتها",
        "7-1 الأزهار", "7-2 التكاثر في النباتات الزهرية",
        "8-1 التراكيب الخلوية والعضيات", "8-2 كيمياء الخلية",
        "9-1 كيف تحصل المخلوقات الحية على الطاقة؟", "9-2 البناء الضوئي", "9-3 التنفس الخلوي",
    ],
    "s2_t1_math": [
        "1-1 خصائص الأعداد الحقيقية", "1-2 العلاقات والدوال", "1-3 دوال خاصة",
        "1-4 تمثيل المتباينات الخطية ومتباينات القيمة المطلقة بيانيًا",
        "1-5 حل أنظمة المتباينات الخطية بيانيًا", "1-6 البرمجة الخطية والحل الأمثل",
        "2-1 مقدمة في المصفوفات", "2-2 العمليات على المصفوفات", "2-3 ضرب المصفوفات",
        "2-4 المحددات وقاعدة كرامر", "2-5 النظير الضربي للمصفوفة وأنظمة المعادلات الخطية",
        "3-1 الأعداد المركبة", "3-2 القانون العام والمميز", "3-3 العمليات على كثيرات الحدود",
        "3-4 قسمة كثيرات الحدود", "3-5 دوال كثيرات الحدود", "3-6 حل معادلات كثيرات الحدود",
        "3-7 نظريتا الباقي والعوامل", "3-8 الجذور والأصفار",
        "4-1 العمليات على الدوال", "4-2 العلاقات والدوال العكسية",
        "4-3 دوال ومتباينات الجذر التربيعي", "4-4 الجذر النوني", "4-5 العبارات الجذرية",
        "4-6 الأسس النسبية", "4-7 حل المعادلات والمتباينات الجذرية",
    ],
    "s2_t1_english": [
        "Unit 1: Connected by Technology", "Unit 2: Crime Doesn't Pay",
        "Unit 3: Far and Away", "Unit 4: TV Around the World",
        "Unit 5: Working 9 to 5", "Unit 6: Going Green",
    ],
    "s2_t1_kafaayat": [
        "العطف", "التوكيد", "النعت", "البدل", "النداء", "الاستثناء", "التعجب", "أحكام العدد",
        "الألف المتطرفة", "الحذف والزيادة في الكتابة", "وصل الكلمات وفصلها",
        "عناصر الفعل القرائي", "مستويات القراءة ومهاراتها", "النقد والإبداع في ضوء المقروء",
        "خطوات كتابة النص العلمي", "الوصف العلمي", "البرهنة والاستدلال المنطقي",
        "عناصر الموقف الإقناعي", "العناصر المؤثرة في التواصل الإقناعي",
    ],
    "s2_t1_history": [
        "مفهوم التاريخ ومصادره", "نشأة التدوين التاريخي عند المسلمين",
        "نماذج مختارة من مؤلفات المؤرخين المسلمين", "منهج تدوين التاريخ عند المسلمين",
        "مهارات التفكير في التاريخ", "مصادر التاريخ الوطني",
        "الموقع", "الآثار والمصادر الكلاسيكية", "الكتابة والشعر", "أسواق العرب",
        "الشخصية العربية", "الممالك العربية القديمة", "معالم تاريخية إسلامية",
        "جذور تأسيس الدولة السعودية: استقرار بني حنيفة",
        "جذور تأسيس الدولة السعودية: نشأة المدن",
        "تأسيس الدولة السعودية الأولى", "توحيد مناطق الدولة السعودية الأولى",
        "نظم الدولة السعودية الأولى وحضارتها",
        "تأسيس الدولة السعودية الثانية", "الإمام فيصل بن تركي", "نهاية الدولة السعودية الثانية",
        "استرداد الرياض وتوحيد المملكة", "أسس المملكة العربية السعودية",
        "ملوك المملكة العربية السعودية وإنجازاتهم", "خدمة الحرمين الشريفين",
        "الإمام محمد بن سعود", "الإمام تركي بن عبدالله",
        "الملك عبدالعزيز", "الملك سلمان بن عبدالعزيز",
    ],
}

_LESSON_CACHE = {}


def load_lessons_override():
    try:
        with open(os.path.join(BOOKS_DIR, "lessons.json"), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def subject_meta(code):
    """اسم المادة والصف والفصل من الكتالوج، أو None إذا الكود غير معروف."""
    ov = _catalog_override()
    for st in STAGES:
        for y in range(1, st["years"] + 1):
            yar, yen = year_names(st["key"], y)
            for tn, tar, ten in TERMS:
                for slug, sar, sen in subjects_for(st["key"], y, tn, ov):
                    if f"{st['key']}{y}_t{tn}_{slug}" == code:
                        return {"code": code, "ar": sar, "en": sen, "year_ar": yar,
                                "year_en": yen, "term_ar": tar, "term_en": ten}
    return None


def _clean_lesson_title(t):
    t = re.sub(r"\s+", " ", str(t or "")).strip(" .-–—:：")
    t = re.sub(r"\.{2,}.*$", "", t).strip()
    return t


def _lessons_from_book(code):
    """دروس المادة من فهرس الكتاب المرفوع (TOC) أو عناوين الدروس في صفحاته الأولى."""
    path = book_path(code)
    if not path:
        return []
    try:
        stamp = os.path.getmtime(path)
    except OSError:
        return []
    hit = _LESSON_CACHE.get(code)
    if hit and hit[0] == stamp:
        return hit[1]
    titles, seen = [], set()

    def add(t):
        t = _clean_lesson_title(t)
        k = norm(t)
        if 3 <= len(t) <= 90 and k and k not in seen:
            seen.add(k)
            titles.append(t)

    try:
        doc = fitz.open(path)
        try:
            for lvl, title, _page in doc.get_toc() or []:
                if lvl <= 2:
                    add(title)
            if len(titles) < 3:
                pat = re.compile(r"^\s*(\d{1,2}\s*[-–]\s*\d{1,2})\s*[:：\-–]?\s*(\S.{2,70})$")
                for i in range(min(14, doc.page_count)):
                    for line in (doc[i].get_text() or "").splitlines():
                        m = pat.match(line.strip())
                        if m:
                            add(f"{m.group(1).replace(' ', '')} {m.group(2)}")
        finally:
            doc.close()
    except Exception:
        titles = []
    titles = titles[:90]
    _LESSON_CACHE[code] = (stamp, titles)
    return titles


_LESSONS_DATA = None
def _lessons_data():
    global _LESSONS_DATA
    if _LESSONS_DATA is None:
        try:
            with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "lessons_data.json"), encoding="utf-8") as f:
                _LESSONS_DATA = json.load(f)
        except Exception:
            _LESSONS_DATA = {}
    return _LESSONS_DATA

def lessons_for(code):
    """قائمة دروس المادة مع رابط شرح كل درس في قناة عين."""
    meta = subject_meta(code)
    if not meta:
        return None
    raw = load_lessons_override().get(code)
    source = "admin" if raw else ""
    if not raw:
        raw = [{"title": t, "url": (f"https://www.youtube.com/watch?v={v}" if v else "")}
               for t, v in _lessons_data().get(code, [])]
        source = "ein" if raw else ""
    if not raw:
        raw = LESSONS_SEED.get(code)
        source = "seed" if raw else ""
    if not raw:
        raw = _lessons_from_book(code)
        source = "book" if raw else ""
    lessons = []
    for item in raw or []:
        if isinstance(item, dict):
            title, url = _clean_lesson_title(item.get("title")), (item.get("url") or "").strip()
        else:
            title, url = _clean_lesson_title(item), ""
        if not title:
            continue
        if not url.startswith(("http://", "https://")):
            q = re.sub(r"^\d{1,2}[-–]\d{1,2}\s*", "", title)
            url = EIN_SEARCH + quote(f"عين دروس {q} {meta['ar']} {meta['year_ar']}")
        lessons.append({"title": title, "url": url})
    return {"subject": meta, "lessons": lessons, "source": source,
            "all_url": EIN_SEARCH + quote(f"عين دروس {meta['ar']} {meta['year_ar']} {meta['term_ar']}")}



# ═════════════════════════ معالجة النص العربي ═════════════════════════
_DIAC = re.compile(r"[\u0610-\u061A\u064B-\u065F\u0670\u06D6-\u06ED\u0640]")
_PUNCT = re.compile(r"[^\w\s]", re.UNICODE)


def norm(s: str) -> str:
    s = unicodedata.normalize("NFKC", s or "")
    s = _DIAC.sub("", s)
    for a, b in (("أ", "ا"), ("إ", "ا"), ("آ", "ا"), ("ٱ", "ا"), ("ى", "ي"), ("ة", "ه"),
                 ("ؤ", "و"), ("ئ", "ي")):   # توحيد صور الهمزة حتى لا تضيع الكلمة بسبب خطأ إملائي
        s = s.replace(a, b)
    s = _PUNCT.sub(" ", s.lower())
    return re.sub(r"\s+", " ", s).strip()


_STOP = {norm(w) for w in
         ("ما ماذا ماهو ماهي من هو هي هل كيف لماذا ليش ليه متى اين وين في على عن الى ذلك هذا هذه الذي التي "
          "ايش وش شو ايه اذكر عرف وضح اشرح علل فسر عدد لي لنا معنى "
          # كلمات طلب عامية/أفعال أمر: تصف نوع الطلب لا موضوعه، فلا تُستخدم في البحث داخل الكتاب
          "ابي ابغى ابغا عطني اعطني جيب طلع وريني ورني هات لخص تلخيص قارن مقارنه اختبرني اختبار "
          "سوال سؤال اسئله اسئلة حل حلها احسب اوجد مثال امثله شرح فهمني بسرعه مره تكفى بليز يعني قصدي "
          "وش ليش ليه كيف عطني جيبلي طلعلي لخصلي قارنبين اختبرني القانون التعريف اشرحها اكثر والمثال طيب زين تمام الحين ذا هذي وشو شنو علمني درسني راجعلي حق حقت بتاع كم قد تسوي يسوي وشو").split()}

# كلمات شائعة تتكرر في فقرات كثيرة: لا تُحسب وحدها دليلاً على موضع الجملة
_COMMON = _STOP | {norm(w) for w in "ينص قانون القانون على أن بين يساوي يكون تكون في من إلى عن لا ما هو هي ذلك هذه هذا الذي التي كل أي عند لدى لدى نحو قبل بعد أيضا كما قد لقد إن لم لن".split()}

# مرادفات بحث محلية: تحوّل عامية الطالب وأخطاءه الشائعة إلى مصطلحات الكتاب الفصحى
# (مفرد/جمع وصيغ بديلة) حتى تصل الصفحة الصحيحة من أول مرة دون إعادة صياغة من الطالب.
_SYNONYMS = {
    "كتله": "كتلة كتل نظام مغلق لا يكتسب لا يفقد",
    "كتل": "كتلة كتل",
    "حفظ": "محفوظ ثابت لا يتغير",
    "زخم": "زخم كمية التحرك",
    "دفع": "دفع قوة زمن تغير الزخم",
    "قانون": "قانون معادلة علاقة صيغة",
    "قوانين": "قانون معادلات علاقات",
    "وحده": "وحدة قياس وحدات",
    "طاقه": "طاقة شغل",
    "سرعه": "سرعة سرعات معدل",
    "تسارع": "تسارع عجلة",
    "قوه": "قوة قوى نيوتن",
    "وزن": "وزن جاذبية كتلة",
    "جسم": "جسم أجسام",
    "اجسام": "جسم أجسام",
    "خليه": "خلية خلايا",
    "خلايا": "خلية خلايا",
    "حيوان": "حيوان حيوانات",
    "حيوانات": "حيوان حيوانات",
    "نبات": "نبات نباتات",
    "نباتات": "نبات نباتات",
    "فقاريات": "فقاريات فقارية",
    "لافقاريات": "لافقاريات لافقارية",
    "صفحه": "صفحة صفحات",
    "تعريف": "تعريف يعرف يسمى يطلق مصطلح",
    "مثال": "مثال أمثلة تطبيق",
    "امثله": "مثال أمثلة",
    "جدول": "جدول قوانين",
    "مقارنه": "مقارنة فرق اختلاف تشابه",
    "فرق": "فرق اختلاف مقارنة",
    "سبب": "سبب لأن يرجع إلى",
    "ليش": "سبب لأن",
    "كيف": "طريقة خطوات كيفية",
    "وحدهقياس": "وحدة قياس",
    "رمز": "رمز يرمز له",
    "معادله": "معادلة قانون علاقة",
    "مساله": "مسألة مثال حل",
    "اختبار": "اختبار أسئلة تقويم",
    "ملخص": "ملخص مراجعة أهم",
    "درس": "درس شرح",
    "فيزيا": "فيزياء",
    "احيا": "أحياء",
    "كيميا": "كيمياء",
    "حركيه": "حركية حركة",
    "وضع": "وضع جاذبية ارتفاع",
    "جاذبيه": "جاذبية جذب",
    "عزم": "عزم دوران قوة",
    "شغل": "شغل قوة إزاحة",
    "قدره": "قدرة شغل زمن",
    "احتكاك": "احتكاك سطح قوة",
    "دورانيه": "دورانية زاوية دوران",
    "زاويه": "زاوية زاوي",
    "تصادم": "تصادم زخم نظام مغلق",
    "وسايد": "وسائد هوائية زمن قوة",
    "تمثيل": "تمثيل ضوئي بناء ضوئي",
    "ضويي": "ضوئي ضوء",
    "فقاريه": "فقارية فقاريات",
    "لافقاريه": "لافقارية لافقاريات",
    "ثابت": "ثابت قيمة مقدار يرمز",
    "جذب": "جذب جاذبية تجاذب",
    "كوني": "كوني عام نيوتن",
    "كونيه": "كوني عام",
    "جاذبيه": "جاذبية جذب تجاذب",
    "نيوتن": "نيوتن قانون جذب",
    "مدار": "مدار مدارات إهليليجي",
    "كوكب": "كوكب كواكب",
    "قمر": "قمر اصطناعي مدار",
    "دوري": "دوري زمن دوري",
    "بؤره": "بؤرة بؤرتين",
    "اهليليجي": "إهليليجي إهليليجية مدار",
    "مجال": "مجال شدة",
    "كفاءه": "كفاءة فائدة ميكانيكية",
    "فائده": "فائدة ميكانيكية كفاءة",
    "ميكانيكيه": "ميكانيكية آلات فائدة",
    "اله": "آلة آلات فائدة ميكانيكية",
    "الات": "آلات آلة فائدة",
    "ازاحه": "إزاحة مسافة",
    "مسافه": "مسافة بعد إزاحة",
    "بعد": "بعد مسافة نصف قطر",
    "نصف": "نصف قطر مسافة",
    "قطر": "قطر نصف قطر",
    "كتله": "كتلة كتل نظام مغلق لا يكتسب لا يفقد",
    "معزول": "معزول نظام مغلق محصلة قوى خارجية صفر",
    "مغلق": "مغلق نظام لا يكتسب لا يفقد كتلة",
    "محصله": "محصلة قوى خارجية صفر",
    "خارجيه": "خارجية قوى محصلة",
    "وسائد": "وسائد هوائية زمن تصادم قوة",
    "هوائيه": "هوائية وسائد",
    "منحنى": "منحنى قوة زمن مساحة دفع",
    "مساحه": "مساحة منحنى دفع",
    "حراره": "حرارة طاقة حرارية",
    "كهرباء": "كهرباء تيار جهد مقاومة",
    "تيار": "تيار كهربائي أمبير",
    "جهد": "جهد كهربائي فولت",
    "مقاومه": "مقاومة أوم تيار جهد",
    "موجات": "موجات موجة تردد طول موجي",
    "تردد": "تردد هرتز زمن دوري",
    "ضوء": "ضوء انعكاس انكسار عدسة مرآة",
    "عدسه": "عدسة بؤرة صورة",
    "مراه": "مرآة انعكاس صورة",
    "ذره": "ذرة نواة إلكترون بروتون نيوترون",
    "الكترون": "إلكترون شحنة ذرة",
    "عنصر": "عنصر عناصر جدول دوري",
    "مركب": "مركب كيميائي عناصر",
    "تفاعل": "تفاعل كيميائي نواتج متفاعلات",
    "حمض": "حمض قاعدة هيدروجين",
    "قاعده": "قاعدة حمض",
    "نواه": "نواة خلية ذرة",
    "غشاء": "غشاء خلوي خلية نفاذية",
    "ميتوكندريا": "ميتوكندريا طاقة خلية تنفس خلوي",
    "بلاستيدات": "بلاستيدات خضراء تمثيل ضوئي",
    "تنفس": "تنفس خلوي طاقة أكسجين",
    "وراثه": "وراثة جينات صفات كروموسوم",
    "جين": "جين جينات وراثة صفة",
    "كروموسوم": "كروموسوم جينات وراثة",
    "ثدييات": "ثدييات شعر غدد لبنية",
    "زواحف": "زواحف حراشف بيض",
    "برمائيات": "برمائيات ضفدع جلد رطب",
    "اسماك": "أسماك خياشيم زعانف",
    "حشرات": "حشرات أرجل مفصلية",
    "رخويات": "رخويات صدفة قدم عضلية",
    "شوكيات": "شوكيات جلد أقدام أنبوبية",
    "حبليات": "حبليات حبل ظهري حبل عصبي",
}

# تلميحات مرادفات إضافية فقط (لا يعتمد عليها النظام): الحل العام لأي مادة هو فهم النية +
# التصحيح الإملائي من مفردات الكتاب نفسه + اشتقاق جملة التحديد من الصفحة + بوابة جودة عامة.
_PHRASE_SYNONYMS = {
    "ثابت الجذب الكوني": "ثابت الجذب الكوني ثابت الجاذبية قانون الجذب الكوني العام نيوتن G قيمة ثابت",
    "ثابت الجاذبيه": "ثابت الجذب الكوني ثابت الجاذبية قانون الجذب الكوني العام نيوتن G",
    "قانون الجذب الكوني": "قانون الجذب الكوني العام نيوتن ثابت الجذب الكوني قوة جذب كتلتين مربع المسافة",
    "الجذب العام": "قانون الجذب الكوني العام نيوتن ثابت الجذب",
    "حفظ الزخم": "حفظ الزخم نظام مغلق معزول لا يتغير زخم قبل بعد تصادم",
    "حفظ الكتله": "نظام مغلق لا يكتسب كتلة ولا يفقدها كتلة ثابتة",
    "قانون كبلر الاول": "القانون الأول لكبلر مدارات إهليليجية الشمس إحدى البؤرتين",
    "قانون كبلر الثاني": "القانون الثاني لكبلر مساحات متساوية أزمان متساوية خط وهمي الشمس",
    "قانون كبلر الثالث": "القانون الثالث لكبلر مربع النسبة الزمنين الدوريين مكعب النسبة بعديهما الشمس",
    "الزمن الدوري": "زمن دوري قمر اصطناعي كوكب مدار نصف قطر",
    "مجال الجاذبيه": "مجال الجاذبية شدة تسارع جاذبية سطح كوكب",
    "طاقه حركيه": "طاقة حركية نصف كتلة مربع سرعة",
    "طاقه الوضع": "طاقة وضع جاذبية كتلة تسارع ارتفاع",
    "حفظ الطاقه": "حفظ الطاقة الميكانيكية حركية وضع مجموع ثابت",
    "الفائده الميكانيكيه": "فائدة ميكانيكية قوة مقاومة قوة مؤثرة آلات لا توجد وحدة",
    "كميه التحرك": "زخم كمية تحرك كتلة سرعة متجهة",
    "النظام المغلق": "نظام مغلق لا يكتسب كتلة ولا يفقدها",
    "النظام المعزول": "نظام معزول محصلة قوى خارجية صفر",
    "الوسائد الهوائيه": "وسائد هوائية زيادة زمن تصادم تقليل قوة دفع",
    "التمثيل الضوئي": "تمثيل ضوئي بناء ضوئي بلاستيدات خضراء جلوكوز أكسجين",
    "التنفس الخلوي": "تنفس خلوي ميتوكندريا طاقة جلوكوز أكسجين",
}

# تصحيح إملائي محلي فوري لأشهر كلمات المناهج كما يكتبها الطلاب خطأً
# (المفاتيح بصيغة norm: ة→ه، ئ→ي...). يُطبَّق قبل البحث فقط، ولا يُعرض على الطالب ولا يصحح لغته.
_SPELL_FIX = {
    "كتله": "كتلة", "الكته": "كتلة", "كتلا": "كتلة",
    "زخن": "زخم", "زحم": "زخم", "الزخمم": "زخم",
    "دفعع": "دفع", "طاقه": "طاقة", "الطاقة": "طاقة",
    "حركيه": "حركية", "حركييه": "حركية", "حركي": "حركية",
    "وضعع": "وضع", "جاذبيه": "جاذبية", "جازبيه": "جاذبية", "جادبيه": "جاذبية",
    "تسارعع": "تسارع", "تصارع": "تسارع", "سرعه": "سرعة", "سرعا": "سرعة",
    "عزمم": "عزم", "شغلل": "شغل", "قدره": "قدرة", "قددره": "قدرة",
    "احتكاكك": "احتكاك", "احتقاق": "احتكاك",
    "فقارياتت": "فقاريات", "فقريات": "فقاريات", "لافقارياتت": "لافقاريات",
    "لافقريات": "لافقاريات", "خليه": "خلية", "خليا": "خلية",
    "تمثيل": "تمثيل", "ضويي": "ضوئي", "ضوءي": "ضوئي",
    "قوه": "قوة", "قوا": "قوة", "نيوتنن": "نيوتن",
    "تصادمم": "تصادم", "دورانيه": "دورانية", "زاويه": "زاوية",
    "كبلرر": "كبلر", "جولل": "جول", "واطط": "واط",
}
_PHRASE_FIX = [
    ("النضام المقفل", "تعريف النظام المغلق"), ("النظام المقفل", "تعريف النظام المغلق"),
    ("النضام المغلق", "تعريف النظام المغلق"), ("ما يطلع منه شي", "تعريف النظام المغلق"),
    ("ما يطلع منه شيء", "تعريف النظام المغلق"), ("الثابت حق الجذب", "ثابت الجذب الكوني قيمة"),
    ("ثابت الجذب كم", "ثابت الجذب الكوني قيمة"), ("كبلر حق الكواكب البعيده", "قانون كبلر الثالث"),
    ("كبلر حق الكواكب البعيدة", "قانون كبلر الثالث"), ("الزخم يضيع", "قانون حفظ الزخم لا يتغير"),
    ("حفظ الكتله", "حفظ كتلة نظام مغلق لا يكتسب لا يفقد"),
    ("الطاقه الحركيه", "طاقة حركية"), ("طاقه حركيه", "طاقة حركية"),
    ("طاقه الوضع", "طاقة وضع جاذبية"), ("التمثيل الضويي", "تمثيل ضوئي"),
    ("لا فقاريات", "لافقاريات"), ("الفقاريات واللافقاريات", "فقاريات لافقاريات"),
    ("قانون الزخن", "قانون زخم"), ("حفظ الزخن", "حفظ زخم"),
]


def correct_query(query):
    """يصحح أشهر أخطاء الطلاب الإملائية محلياً قبل البحث (لا يغيّر سؤال الطالب المعروض)."""
    q = " " + norm(query) + " "
    for wrong, right in _PHRASE_FIX:
        q = q.replace(" " + norm(wrong) + " ", " " + norm(right) + " ")
    out = []
    for w in q.split():
        base = w[2:] if w.startswith("ال") and len(w) > 4 else w
        if base == w and len(w) > 4 and w[0] in "بل":   # بالطاقه/للكتله
            base = w[1:]
            if base.startswith("ال") and len(base) > 4:
                base = base[2:]
        out.append(norm(_SPELL_FIX.get(w) or _SPELL_FIX.get(base) or w))
    return " ".join(out)


# مرادفات عامية عامة لأي مادة (لغة الطالب لا موضوع بعينه)
_GENERIC_COLLOQUIAL = {
    "مقفل": "مغلق", "مسكر": "مغلق", "يطلع": "يخرج يفقد خروج", "يطلعش": "يخرج يفقد",
    "يدخل": "يدخل يكتسب دخول", "يضيع": "لا يتغير محفوظ ثابت حفظ", "يختفي": "لا يتغير محفوظ ثابت",
    "ينقص": "لا يتغير ثابت محفوظ", "يزيد": "يتغير يزداد", "بعيده": "بعيد بعد مسافة",
    "بعيد": "بعد مسافة", "قريب": "قرب مسافة", "شي": "شيء", "شيء": "شيء",
    "حق": "", "كم": "قيمة مقدار يساوي", "قيمته": "قيمة يساوي مقدار",
    "وحدته": "وحدة قياس", "وحده": "وحدة قياس", "رمزه": "رمز يرمز له",
    "اسمه": "يسمى يطلق عليه اسم", "يسمونه": "يسمى يطلق عليه",
}

def local_search_terms(query):
    """مصطلحات فصحى مرادفة لبحث الكتاب، مشتقة من كلمات الطالب كما كتبها (عامية أو مختصرة)."""
    out = []
    for w in norm(query).split():
        for e in norm(_GENERIC_COLLOQUIAL.get(w, "")).split():
            if e not in out:
                out.append(e)
    qn = " " + norm(query) + " "
    for phrase, extra in _PHRASE_SYNONYMS.items():
        if " " + norm(phrase) + " " in qn or norm(phrase) in qn:
            for e in norm(extra).split():
                if e not in out:
                    out.append(e)
    if re.search(r"(?<![A-Za-z])[A-Za-z](?![A-Za-z])", query or ""):
        # رمز مفرد بأي مادة: ابحث عن الرمز وقيمته ووحدته كما يرد بالكتاب
        out += [e for e in norm("رمز يرمز له قيمة ثابت وحدة قياس").split() if e not in out]
    for w in correct_query(query).split():
        variants = [w]
        if w.startswith("وال") and len(w) > 5:
            variants.append(w[3:])
        if w.startswith("ال") and len(w) > 4:
            variants.append(w[2:])
        for extra in " ".join(_SYNONYMS.get(v, "") for v in variants).split():
            e = norm(extra)
            if e and e not in out:
                out.append(e)
    return " ".join(out)


_REQ_PATTERNS = [
    ("جدول قوانين", ("جدول", "قوانين", "كل القوانين")),
    ("سؤال اختبار", ("اختبرني", "اختبار", "اسئله", "أسئلة", "سوال اختيار", "اختيار من متعدد")),
    ("مقارنة", ("قارن", "مقارنه", "مقارنة", "الفرق بين", "فرق بين", "وش الفرق")),
    ("تلخيص", ("لخص", "تلخيص", "ملخص", "اختصر")),
    ("شرح مثال", ("مثال", "امثله", "أمثلة", "شرح المثال")),
    ("مسألة حسابية", ("احسب", "اوجد", "أوجد", "حلها", "حل المساله", "حل المسألة", "كم يساوي", "ما مقدار")),
    ("قانون", ("قانون", "معادله", "معادلة", "صيغه", "صيغة")),
    ("تعريف", ("تعريف", "عرف", "ما هو", "ماهو", "ايش هو", "وش هو", "وش يعني", "معنى")),
]

_DEF_PREFIXES = ("ماهو", "ماهي", "ما هو", "ما هي", "ايش هو", "ايش هي", "وش هو", "وش هي",
                 "وش يعني", "ايش يعني", "يعني ايش", "يعني وش", "شنو", "شو هو", "عرف", "تعريف", "معنى")

def canonical_query(query):
    """صيغة واحدة لأي مادة: «ماهو X»=«تعريف X»=«ايش هو X»=«وش يعني X»=«X وشو»=«X؟» (مصطلح وحده)،
    و«الثابت حق الجذب كم»=«قيمة الثابت الجذب». فهم نية عام لا يعتمد على أسئلة بعينها."""
    q = norm(query)
    q = re.sub(r"\s+(وشو|شنو|ايش|وش|شو)$", "", q).strip()
    wants_value = bool(re.search(r"(^|\s)(كم|قد ايش|قيمته|قيمتها|مقداره|مقدارها)(\s|$)", q))
    q = re.sub(r"(^|\s)(حق|حقت|بتاع)(\s|$)", " ", q)
    q = re.sub(r"(^|\s)(كم|قد ايش)(\s|$)", " ", q)
    q = re.sub(r"\s+", " ", q).strip()
    for pre in sorted(_DEF_PREFIXES, key=len, reverse=True):
        pn = norm(pre)
        if q == pn:
            return q
        if q.startswith(pn + " "):
            q = "تعريف " + q[len(pn) + 1:]
            break
    else:
        content = [w for w in q.split() if w not in _STOP and len(w) >= 3]
        # مصطلح وحده أو مصطلحان بلا فعل طلب = طلب تعريف (أي مادة)
        if not wants_value and 1 <= len(content) <= 2 and len(q.split()) <= 3 and not any(
                k in q for k in ("قانون", "قارن", "احسب", "جدول", "اختبر", "لخص", "مثال")):
            q = "تعريف " + q
    if wants_value and "قيمه" not in q and "قيمة" not in q:
        q = (q + " قيمة").strip()
    return q

def parse_intent(query):
    """نية الطالب عموماً لأي مادة/صياغة ضعيفة: نوع الطلب + هل يريد قيمة/وحدة/رمزاً/نص قانون."""
    q = norm(query)
    kind = classify_request(query)
    return {
        "kind": kind,
        "wants_value": bool(re.search(r"(كم|قيمه|قيمة|مقدار|ثابت|يساوي كم)", q)),
        "wants_unit": bool(re.search(r"(وحده|وحدة|وحدته|وحدتها)", q)) or kind == "قانون",
        "wants_symbol": bool(re.search(r"(رمز|رمزه|رمزها|يرمز)", q)),
        "is_law": kind == "قانون" or "قانون" in q,
        "is_def": kind == "تعريف",
        "is_compare": kind == "مقارنة",
        "yes_no": bool(re.search(r"(ولا لا|او لا|يضيع|يختفي|ينقص|يتغير|يبقى|يظل)", q)),
        "descriptive": bool(re.search(r"(اللي|الي|الذي|ما يطلع|ما يدخل|وش اسمه|ايش اسمه|اسمه ايش)", q)),
    }

def classify_request(query):
    """تصنيف محلي فوري لنوع طلب الطالب (بدون موديل) يُمرَّر للتعليمات فلا يضيع الموديل وقتاً في التخمين."""
    q = " " + norm(query) + " "
    if canonical_query(query).startswith("تعريف ") and not any(k in q for k in ("احسب", "اوجد", "جدول", "اختبرني", "قارن")):
        return "تعريف"
    if re.search(r"\d", query or "") and any(k in q for k in ("احسب", "اوجد", "حل", "كم", "مقدار")):
        return "مسألة حسابية"
    for kind, keys in _REQ_PATTERNS:
        if any(norm(k) in q for k in keys):
            return kind
    return "شرح/تعريف"

# إشارات مختصرة تعتمد على السياق: «ذي/هذا/نفسه/كمل/ليش/كيف يعني» لا معنى لها وحدها
_REF_WORDS = {norm(w) for w in "ذي هذي هذا هذه ذا نفسه نفسها كمل كمّل ليش ليه والمثال اشرحها اشرحه كذا طيب وبعدين".split()}
_REF_PHRASES = ("كيف يعني", "وش يعني", "ايش يعني", "يعني ايش", "يعني وش", "كمل الشرح", "اشرح اكثر", "اشرحها اكثر")


def is_followup_ref(query):
    """هل السؤال إشارة/اختصار يعتمد على آخر سؤال وجواب؟ (محلياً، دون موديل)"""
    q = norm(query)
    if any(norm(p) in q for p in _REF_PHRASES):
        return True
    words = q.split()
    return bool(words) and any(w in _REF_WORDS for w in words) and len(words) <= 6


def needs_context(query):
    """سؤال إشارة بلا موضوع أصلاً (ليش؟/كمل/ذي وش؟): لا يمكن فهمه دون سياق سابق."""
    q = norm(query)
    if not is_followup_ref(query):
        return False
    content = [w for w in q.split() if w not in _STOP and w not in _REF_WORDS and len(w) >= 3]
    return not content


# كشف المادة/الدرس محلياً من كلمات السؤال لتضييق البحث وتمريره للتعليمات
_TOPIC_HINTS = [
    ("فيزياء – الزخم وحفظه", "زخم دفع تصادم نظام مغلق معزول وسائد هوائية كمية التحرك"),
    ("فيزياء – الشغل والطاقة والآلات", "شغل قدرة طاقة حركية طاقة وضع آلات فائدة ميكانيكية كفاءة"),
    ("فيزياء – الطاقة وحفظها", "طاقة حركية طاقة وضع حفظ الطاقة ميكانيكية"),
    ("فيزياء – الحركة الدورانية", "عزم سرعة زاوية تسارع زاوي دوران زاوية"),
    ("فيزياء – الجاذبية", "جاذبية جذب كوني كبلر قمر اصطناعي مدار"),
    ("فيزياء – الاحتكاك والقوى", "احتكاك قوة نيوتن وزن تسارع"),
    ("أحياء – الفقاريات واللافقاريات", "فقاريات لافقاريات أسماك برمائيات زواحف طيور ثدييات حشرات رخويات"),
    ("أحياء – الخلية", "خلية خلايا نواة غشاء سيتوبلازم ميتوكندريا"),
    ("أحياء – النبات والتمثيل الضوئي", "تمثيل ضوئي نبات نباتات بلاستيدات بناء ضوئي"),
    ("كيمياء – الذرة والعناصر", "ذرة عنصر عناصر دوري إلكترون بروتون"),
]


def detect_topic(query):
    """أقرب مادة/درس من كلمات السؤال (بعد التصحيح الإملائي)، أو '' إن لم يتضح."""
    q = set(correct_query(query).split())
    best, score = "", 0
    for topic, keys in _TOPIC_HINTS:
        # مطابقة تتحمل اللواحق: زخمها/كتلتها/سرعتها تُحسب على زخم/كتلة/سرعة
        s = sum(1 for k in norm(keys).split()
                if any(w == k or w == "ال" + k or (len(k) >= 3 and w.startswith(k)) for w in q))
        if s > score:
            best, score = topic, s
    return best if score else ""


def clean_history(history):
    """سياق محادثة خفيف وآمن: آخر سؤال وجواب فقط، بحد طول صارم، دون تخزين دائم."""
    if not history:
        return ""
    h = str(history).strip()[:1200]
    return h

def _ctx_block(query, history=""):
    kind = classify_request(query)
    out = f"نوع الطلب (مصنّف محلياً): {kind}. أجب بالشكل المناسب لهذا النوع مباشرة.\n"
    _it = parse_intent(query)
    _needs = [n for n, k in (("القيمة الرقمية", "wants_value"), ("وحدة القياس", "wants_unit"),
                             ("الرمز", "wants_symbol"), ("نص القانون بالكلمات ثم رموزه", "is_law")) if _it[k]]
    if _needs:
        out += "الطالب يطلب صراحة/ضمناً: " + "، ".join(_needs) + "؛ لا تكتفِ بالتعريف العام دونها إن وُجدت في الكتاب.\n"
    if _it["descriptive"]:
        out += "سؤال الطالب وصفي بلا اسم المصطلح؛ استنتج المصطلح المقصود من وصفه ومن صفحات الكتاب، واذكر اسمه كما في الكتاب ثم عرّفه.\n"
    if _it["yes_no"]:
        out += "سؤال الطالب نعم/لا عن ثبات شيء أو تغيره؛ ابدأ بالحكم الصريح (يبقى ثابتاً/لا يتغير أو يتغير) ثم الشرط والنص من الكتاب.\n"
    fixed = correct_query(query)
    if fixed and fixed != norm(query):
        out += f"صياغة السؤال بعد تصحيح إملائي محلي (للفهم والبحث فقط): {fixed}\n"
    h = clean_history(history)
    topic = detect_topic((h[-300:] + " " + query) if (h and is_followup_ref(query)) else query)
    if topic:
        out += f"المادة/الدرس المحتمل (مكتشف محلياً): {topic}. ضيّق إجابتك وبحثك في هذا الدرس ما لم تدل الصفحات على غيره.\n"
    if h:
        out += ("سياق المحادثة السابق (آخر سؤال وجواب فقط، للربط إذا قال الطالب: والمثال؟/اشرحها أكثر/طيب والقانون؟؛ "
                f"لا تعتبره مصدراً للمعلومة، المصدر هو الكتاب المرفق): {h}\n")
        if is_followup_ref(query):
            out += ("سؤال الطالب الحالي إشارة مختصرة (ذي/هذا/نفسه/كمل/ليش/كيف يعني) تعود على السياق السابق؛ "
                    "اربطها بآخر سؤال وجواب وأجب عنها مباشرة دون سؤال توضيح.\n")
    elif needs_context(query):
        out += ("سؤال الطالب إشارة مختصرة بلا سياق سابق وبلا موضوع؛ لا تخمّن، اسأل سؤال توضيح واحداً قصيراً "
                "بخيارين واضحين، واجعل PAGE: 0 وPRINTED_PAGE: 0 واترك EXACT_TEXT فارغاً.\n")
    return out


def _stem(w):
    if w.startswith("ال") and len(w) > 4:
        w = w[2:]
    for suf in ("ات", "ون", "ين", "ان"):
        if len(w) >= 6 and w.endswith(suf):
            return w[:-len(suf)]
    return w


def query_tokens(q: str):
    out = []
    for w in norm(q).split():
        if w in _STOP:
            continue
        w = _stem(w)
        if len(w) >= 2 and w not in out:
            out.append(w)
        if len(w) >= 5 and w[0] in "لبو" and w[1:] not in out:   # لكبلر -> كبلر
            out.append(w[1:])
    return out


def _edit_dist(a, b, cap=2):
    if abs(len(a) - len(b)) > cap:
        return cap + 1
    prev = list(range(len(b) + 1))
    for i, ca in enumerate(a, 1):
        cur = [i]
        for j, cb in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
        if min(cur) > cap:
            return cap + 1
        prev = cur
    return prev[-1]

def fuzzy_correct_with_book(query, idx):
    """تصحيح إملائي عام من مفردات الكتاب نفسه (أي مادة): كلمة الطالب غير الموجودة بالكتاب
    تُقرَّب لأقرب كلمة كتاب متكررة بمسافة تحرير صغيرة، فلا حاجة لقوائم أخطاء خاصة بدرس."""
    try:
        vocab = idx.vocab()
    except Exception:
        return query
    if not vocab:
        return query
    by_first = {}
    for w, c in vocab.items():
        if c >= 1 and len(w) >= 4:
            by_first.setdefault(w[:1], []).append((w, c))
    out = []
    for w in norm(query).split():
        base = w[2:] if w.startswith("ال") and len(w) > 5 else w
        if len(base) < 4 or base in vocab or w in vocab or base in _STOP:
            out.append(w); continue
        cap = 1 if len(base) < 7 else 2
        best = None
        for cand, freq in by_first.get(base[:1], []):
            d = _edit_dist(base, cand, cap)
            if d <= cap and (best is None or d < best[0] or (d == best[0] and freq > best[2])):
                best = (d, cand, freq)
        out.append(best[1] if best else w)
    return " ".join(out)

# ═════════════════════════ الفهرس (نص الكتاب + OCR للممسوح) ═════════════════════════
class DocIndex:
    def __init__(self, norm_pages, lens, scanned, ocr_done):
        self.norm, self.len = norm_pages, lens
        self.scanned, self.ocr_done = set(scanned), set(ocr_done)
        self._comp = None
        self._comp_ver = -1

    def compact(self):
        ver = len(self.ocr_done)
        if self._comp is None or self._comp_ver != ver:
            self._comp = [p.replace(" ", "") for p in self.norm]
            self._comp_ver = ver
        return self._comp

    def vocab(self):
        if getattr(self, "_vocab", None) is None:
            from collections import Counter
            c = Counter()
            for p in self.norm:
                for w in p.split():
                    if len(w) >= 3:
                        c[w] += 1
                        if w.startswith("ال") and len(w) > 5:
                            c[w[2:]] += 1   # صورة بلا «ال» للتصحيح الإملائي العام
            self._vocab = c
        return self._vocab

    def pending(self):
        return sorted(self.scanned - self.ocr_done)

    def needs_ocr(self):
        return len(self.scanned) > 0.3 * max(1, len(self.norm))

    def pct(self):
        if not self.needs_ocr():
            return 100
        return int(100 * len(self.ocr_done & self.scanned) / max(1, len(self.scanned)))


_IDX = OrderedDict()
_IDX_LOCK = threading.Lock()
_KEY_LOCKS = {}
_OCR_JOBS = {}
_OCR_SEM = threading.Semaphore(8)     # حد أقصى لطلبات OCR المتزامنة عبر كل الكتب
_ANS_CACHE = OrderedDict()
_ANS_LOCK = threading.Lock()


_BOOK_FP = {}
_BOOK_FP_LOCK = threading.Lock()


def book_key(path):
    """بصمة محتوى الملف مفتاحاً للفهرس/الكاش، تُحسب مرة واحدة لكل نسخة ملف
    (تُخزَّن بذاكرة العملية بمفتاح الحجم+وقت التعديل) فلا يُعاد تجهيز كتاب مجهّز."""
    st = os.stat(path)
    sig = (os.path.abspath(path), st.st_size, int(st.st_mtime))
    with _BOOK_FP_LOCK:
        fp = _BOOK_FP.get(sig)
    if fp:
        return fp
    h = hashlib.sha1()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    fp = h.hexdigest()
    with _BOOK_FP_LOCK:
        _BOOK_FP.clear()
        _BOOK_FP[sig] = fp
    return fp


def _cache_file(key):
    return os.path.join(CACHE_DIR, hashlib.sha1(key.encode()).hexdigest() + ".json")


def _save_index(key, idx):
    try:
        p = _cache_file(key)
        with open(p + ".tmp", "w", encoding="utf-8") as f:
            json.dump({"norm": idx.norm, "len": idx.len, "scanned": sorted(idx.scanned),
                       "ocr": sorted(idx.ocr_done)}, f, ensure_ascii=False)
        os.replace(p + ".tmp", p)
    except Exception as e:
        print("[index] save failed:", e)


def _load_index(key):
    try:
        with open(_cache_file(key), encoding="utf-8") as f:
            d = json.load(f)
        return DocIndex(d["norm"], d["len"], d["scanned"], d["ocr"])
    except Exception:
        return None


def get_index(path, key):
    with _IDX_LOCK:
        if key in _IDX:
            _IDX.move_to_end(key)
            return _IDX[key]
        lock = _KEY_LOCKS.setdefault(key, threading.Lock())
    with lock:
        with _IDX_LOCK:
            if key in _IDX:
                return _IDX[key]
        idx = _load_index(key)
        if idx is None:
            doc = fitz.open(path)
            try:
                norms, lens, scanned = [], [], []
                for i, page in enumerate(doc):
                    t = page.get_text("text")
                    n = len(t.strip())
                    norms.append(norm(t))
                    lens.append(n)
                    if n < 40:
                        scanned.append(i)
            finally:
                doc.close()
            idx = DocIndex(norms, lens, scanned, [])
            _save_index(key, idx)
        with _IDX_LOCK:
            _IDX[key] = idx
            while len(_IDX) > 12:
                _IDX.popitem(last=False)
        return idx


OCR_INSTR = ("انسخ كل النص الظاهر في كل صفحة من الصور المرفقة كما هو وبالترتيب (عربي وإنجليزي وأرقام ومعادلات). "
             "ابدأ نص كل صفحة بسطر === PAGE n === حيث n هو الرقم المكتوب في عنوان الصورة. لا تضف أي شرح أو تعليق.")


def _ocr_group(path, group):
    d = fitz.open(path)
    try:
        pages = []
        for i in group:
            pages.append({"label": f"=== PAGE {i + 1} ===", "jpeg": render_jpeg(d[i], OCR_DPI, quality=70)[0]})
    finally:
        d.close()
    with _OCR_SEM:
        raw, _ = run_models(pages, lambda p: OCR_INSTR, prefer="gemini", max_tokens=3500, hedge=25.0)
    parts = re.split(r"===\s*PAGE\s*(\d+)\s*===", raw)
    out = {}
    for j in range(1, len(parts) - 1, 2):
        out[int(parts[j]) - 1] = parts[j + 1].strip()
    return out


def _ocr_worker(path, key, idx):
    pend = idx.pending()
    groups = [pend[i:i + 3] for i in range(0, len(pend), 3)]
    done_count = 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        futs = {ex.submit(_ocr_group, path, g): g for g in groups}
        for f in as_completed(futs):
            try:
                for pi, text in f.result().items():
                    if 0 <= pi < len(idx.norm) and text:
                        idx.norm[pi] = norm(text)
                        idx._comp = None
                        idx.len[pi] = len(text)
                        idx.ocr_done.add(pi)
            except Exception as e:
                print("[ocr] group failed:", type(e).__name__, str(e)[:150])
            done_count += 1
            if done_count % 8 == 0:
                _save_index(key, idx)
    _save_index(key, idx)


def ensure_ocr(path, key, idx, wait=45):
    """يبدأ OCR في الخلفية للكتب الممسوحة. wait=0 يعني ابدأ ولا تنتظر (يُستخدم عند الرفع)."""
    if not idx.needs_ocr() or not idx.pending():
        return
    with _IDX_LOCK:
        th = _OCR_JOBS.get(key)
        if not th or not th.is_alive():
            th = threading.Thread(target=_ocr_worker, args=(path, key, idx), daemon=True)
            _OCR_JOBS[key] = th
            th.start()
    if wait:
        th.join(wait)


def _proximity(page_norm, toks):
    comp = page_norm.replace(" ", "")
    pos = []
    for t in toks:
        ps, start = [], 0
        while len(ps) < 25:
            j = comp.find(t, start)
            if j < 0:
                break
            ps.append(j)
            start = j + 1
        if ps:
            pos.append(ps)
    bonus = 0.0
    for x in range(len(pos)):
        for y in range(x + 1, len(pos)):
            d = min(abs(a - b) for a in pos[x] for b in pos[y])
            bonus += 2.0 / (1 + d / 40.0)
    return min(bonus, 5.0)


_ASSESS_MARKERS = ("تقويمالفصل", "اتقانالمفاهيم", "تطبيقالمفاهيم", "خريطةالمفاهيم",
                   "اسئلةالتقويم", "تدريبات", "تمارين", "مراجعةالفصل", "اختبارالفصل", "تقويم")
def _is_assessment_norm(page_norm):
    c = (page_norm or "").replace(" ", "")
    head = c[:900]
    return any(m in head for m in _ASSESS_MARKERS) or c.count("؟") >= 6

def rank_pages(norm_pages, query, top_n=5, comp=None):
    toks = query_tokens(query)
    if not toks:
        return [], 0.0
    if comp is None:
        comp = [p.replace(" ", "") for p in norm_pages]   # بعض كتب الوزارة فيها مسافات خاطئة داخل الكلمات
    n = len(comp)
    df = {t: sum(1 for p in comp if t in p) for t in toks}
    scored = []
    for i, p in enumerate(comp):
        if not p:
            continue
        sc, hit = 0.0, 0
        for t in toks:
            c = p.count(t)
            if c:
                hit += 1
                sc += (1 + math.log(c)) * math.log(1 + n / (1 + df[t]))
        if not hit:
            continue
        sc *= 0.5 + 0.5 * hit / len(toks)
        for a, b in zip(toks, toks[1:]):
            if a + b in p or b + a in p:
                sc += 1.5
        sc /= (1 + len(p) / 6000.0) ** 0.3
        _qn = norm(query)
        _wants_ex = any(k in _qn for k in ("تقويم", "تدريب", "تمرين", "حل السؤال", "سؤال رقم", "اتقان", "اختبرني"))
        if _is_assessment_norm(norm_pages[i]) and not _wants_ex:
            sc *= 0.25   # صفحة أسئلة/تقويم لا تغلب صفحة الشرح عند سؤال تعريف/قانون
        if any(k in _qn for k in ("قانون", "تعريف", "ينص", "ما هو", "ماهو")):
            if "ينص" in p or "تعريف" in p:
                sc *= 1.7
            if "ينص" in p and "قانون" in p:
                sc *= 1.4
        scored.append((sc, i))
    scored.sort(reverse=True)
    rer = sorted(((sc + _proximity(norm_pages[i], toks), i) for sc, i in scored[:12]), reverse=True)
    top = rer[:top_n]
    return [i for _, i in top], (top[0][0] if top else 0.0)


def page_words(page):
    words = page.get_text("words")
    words.sort(key=lambda w: (w[5], w[6], w[7]))
    return words


def words_to_text(words, limit=3000):
    lines, cur, last = [], [], None
    for w in words:
        key = (w[5], w[6])
        if last is not None and key != last:
            lines.append(" ".join(cur))
            cur = []
        cur.append(unicodedata.normalize("NFKC", w[4]))
        last = key
    if cur:
        lines.append(" ".join(cur))
    return "\n".join(lines)[:limit]


def _line_rects(page):
    """مستطيل كل سطر نصي كامل في الصفحة: {(block,line): Rect} من طبقة نص PDF."""
    out = {}
    for w in page_words(page):
        r = fitz.Rect(w[:4])
        k = (w[5], w[6])
        out[k] = (out[k] | r) if k in out else r
    return out


def _word_seqs(page):
    """تسلسلات كلمات الصفحة بترتيب القراءة: أسطر من الأعلى، وداخل السطر العربي من اليمين.
    نرجع أيضاً ترتيب الاستخراج الأصلي احتياطاً، والمطابقة في الحالتين متجاورة صارمة."""
    words = page_words(page)
    logical = []
    for g in _visual_lines(words):   # أسطر بصرية: لا تنكسر القراءة لو قسّم الاستخراج السطر
        arabic = sum(1 for w in g if _AR_LETTER.search(w[4] or ""))
        logical += sorted(g, key=lambda w: -w[0]) if arabic >= max(1, len(g) // 2) else sorted(g, key=lambda w: w[0])
    return [logical, words]


def _visual_lines(words):
    """أسطر بصرية حقيقية بتجميع الكلمات متقاربة المركز العمودي، لا بمفتاح (block,line)
    الذي قد يقسم السطر الواحد لمجموعات متداخلة فتتكرر الإطارات فوق بعضها."""
    lines = []
    for w in sorted(words, key=lambda w: ((w[1] + w[3]) / 2, w[0])):
        cy = (w[1] + w[3]) / 2
        placed = False
        for line in lines:
            lcy = sum((x[1] + x[3]) / 2 for x in line) / len(line)
            lh = max(x[3] - x[1] for x in line) or 1
            if abs(cy - lcy) <= max(3.0, 0.55 * lh):
                line.append(w)
                placed = True
                break
        if not placed:
            lines.append([w])
    for line in lines:
        line.sort(key=lambda w: w[0])
    lines.sort(key=lambda line: min(w[1] for w in line))
    return lines


def _tight_rects(page, matched):
    """إطار واحد لكل سطر بصري، حدوده الأفقية من أول كلمة مطابقة لآخر كلمة مطابقة
    بنفس السطر فقط (x0/x1 من إحداثيات الكلمات نفسها)، لا عرض السطر كاملاً.
    يُقصّ أي كلمات قبل بداية الجملة أو بعد نهايتها، ويُشترط أن تكون ≥80% من
    الكلمات داخل الإطار من الجملة نفسها وإلا قُصّ لأكثف مقطع أو رُفض."""
    if not matched:
        return []
    matched_set = set(matched)
    rects, retained = [], 0
    for line in _visual_lines(page_words(page)):
        flags = [w in matched_set for w in line]
        if not any(flags):
            continue
        # أكثف مقطع متصل (بترتيب x) يحقق نسبة مطابقة ≥80% ويضم أكبر عدد كلمات مطابقة
        best = None  # (matched_count, ratio, -span, i, j)
        n = len(line)
        for i in range(n):
            if not flags[i]:
                continue
            mc = 0
            for j in range(i, n):
                mc += 1 if flags[j] else 0
                if not flags[j]:
                    continue
                total = j - i + 1
                ratio = mc / total
                if ratio < 0.8:
                    continue
                cand = (mc, ratio, -(line[j][2] - line[i][0]), i, j)
                if best is None or cand > best:
                    best = cand
        if best is None:
            return []
        mc, ratio, _negspan, i, j = best
        if mc < 0.6 * sum(flags):
            if sum(flags) <= 2 and sum(flags) < 0.25 * len(matched_set):
                continue       # كلمات شاردة بسطر مجاور: تُحذف ولا تُسقط التحديد كله
            return []          # المطابقة مبعثرة بالسطر: قصّها يشوه الجملة، ارفض
        run = [line[k] for k in range(i, j + 1) if flags[k]]
        retained += len(run)
        rects.append(fitz.Rect(min(w[0] for w in run), min(w[1] for w in run),
                               max(w[2] for w in run), max(w[3] for w in run)))
    if not rects or len(rects) > 3:
        return []
    if retained < 0.7 * len(matched_set):
        return []
    rects.sort(key=lambda r: (r.y0, r.x0))
    # لا تداخل أبداً: أي تقاطع عمودي بين إطارين متتاليين يُقسم من المنتصف
    for a in range(1, len(rects)):
        if rects[a].y0 < rects[a - 1].y1:
            mid = (rects[a].y0 + rects[a - 1].y1) / 2
            rects[a - 1] = fitz.Rect(rects[a - 1].x0, rects[a - 1].y0, rects[a - 1].x1, mid)
            rects[a] = fitz.Rect(rects[a].x0, mid, rects[a].x1, rects[a].y1)
    return [r for r in rects if r.width > 2 and r.height > 2]


def _rects_of_matched(page, matched):
    return _tight_rects(page, matched)


def _word_forms(raw):
    """صور مقارنة الكلمة: كما هي، ومعكوسة الحروف (طبقات نص عربية مقلوبة)، وبلا مسافات."""
    n = norm(raw).replace(" ", "")
    forms = {n, n[::-1]}
    r = norm((raw or "")[::-1]).replace(" ", "")
    forms.add(r)
    return {f for f in forms if f}


def _sim_forms(nt_word, forms):
    for f in forms:
        if f == nt_word:
            return 2
    for f in forms:
        if len(nt_word) >= 4 and len(f) >= 4 and (nt_word in f or f in nt_word) and abs(len(nt_word) - len(f)) <= 2:
            return 1
        if len(nt_word) >= 4 and abs(len(nt_word) - len(f)) <= 1 and f[:1] == nt_word[:1]:
            prev = list(range(len(f) + 1))
            for i, ca in enumerate(nt_word, 1):
                cur = [i]
                for j, cb in enumerate(f, 1):
                    cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + (ca != cb)))
                prev = cur
            if prev[-1] <= 2:
                return 1
    return 0


def _trim_exact(exact_text, query=""):
    """EXACT_TEXT جملة واحدة قصيرة: إن جاء فقرة/جملتين اختر الجملة الأقرب لسؤال
    الطالب (تعريف النظام المغلق جملته الأخيرة، لا جملة الشرط قبلها)، وإن طالت
    الجملة ابدأ من علامة التعريف (يُسمى/يوصف/ينص) حتى لا يمتد الإطار لما قبلها."""
    clauses = [c.strip() for c in re.split(r"[.!؟?؛;\n]+", exact_text or "") if len(c.split()) >= 3]
    if not clauses:
        return exact_text or ""
    qt = {t for t in norm(query).split() if len(t) >= 3 and t not in _COMMON}
    def score(idx_c):
        idx, c = idx_c
        ct = [t for t in norm(c).split() if t and not t.isdigit()]
        hits = sum(1 for t in ct if t in qt)
        distinct = sum(1 for t in ct if len(t) >= 3 and t not in _COMMON)
        return (hits * 3 + distinct - 0.15 * len(ct) + idx * 0.01)
    chosen = max(enumerate(clauses), key=score)[1] if len(clauses) > 1 else clauses[0]
    words = chosen.split()
    while words and norm(words[-1]) in {norm(w) for w in ("أما", "و", "ثم", "أو")}:
        words.pop()
    _markers = {norm(m) for m in ("ويسمى", "يسمى", "ويُسمى", "يوصف", "ينص", "وينص")}
    for i in range(2, len(words) - 4):
        if norm(words[i]) in _markers:
            words = words[i:]
            break
    chosen = " ".join(words)
    if len(words) > 24:
        markers = {"ويسمى", "يسمى", "ويُسمى", "يوصف", "ينص", "وينص"}
        for i in range(2, len(words) - 4):
            if norm(words[i]) in {norm(m) for m in markers}:
                words = words[i:]
                break
        words = words[:24]
        chosen = " ".join(words)
    return chosen


def _extend_to_sentence_end(page, matched):
    """إكمال الإطار لنهاية جملة الإجابة نفسها (أي مادة): EXACT_TEXT قد يُقصّ عند
    حد كلمات أو نقطة زائفة بطبقة النص، فيضيف الكلمات التالية بترتيب القراءة حتى
    علامة نهاية الجملة، بحد 24 كلمة ودون عبور فجوة عمودية كبيرة أو رقم صفحة."""
    if not matched:
        return matched
    seq = _word_seqs(page)[0]
    pos = {}
    for i, w in enumerate(seq):
        pos.setdefault(w, []).append(i)
    idxs = []
    used = {}
    for w in matched:
        lst = pos.get(w) or []
        k = used.get(w, 0)
        if k < len(lst):
            idxs.append(lst[k]); used[w] = k + 1
    if not idxs:
        return matched
    last = max(idxs)
    if re.search(r"[.؟?؛]\s*$", seq[last][4] or ""):
        return matched
    out = list(matched)
    prev = seq[last]
    for w in seq[last + 1:last + 25]:
        t = unicodedata.normalize("NFKC", w[4] or "").strip()
        if not t:
            continue
        if re.search(r"[.؟?؛]\s*$", t):
            out.append(w); break
        if t.isdigit() or not re.search(r"[\u0621-\u064A]", t):
            if abs(((w[1] + w[3]) / 2) - ((prev[1] + prev[3]) / 2)) > 0.6 * max(1.0, prev[3] - prev[1]):
                break   # سطر معادلة/رقم صفحة لا يُضم للإطار
            out.append(w); prev = w; continue   # أرقام/رموز داخل الجملة لا تقطعها
        gap = w[1] - prev[3]
        if gap > 2.8 * max(1.0, prev[3] - prev[1]):
            break
        out.append(w)
        prev = w
        if re.search(r"[.؟?؛]\s*$", t):
            break
    return out


def locate_rects(page, exact_text, query=""):
    exact_text = _trim_exact(exact_text, query)
    """تحديد احترافي: محاذاة متتابعة (DP) لجملة الإجابة داخل كلمات الصفحة، بأي ترتيب
    قراءة (RTL) وبأي اتجاه حروف، مع عقوبة على الفجوات والأسطر الزائدة. يختار أضيق نافذة
    تحمل أغلب الكلمات المميزة، فلا يمتد الإطار لفقرة كاملة ولا يلتقط كلمات متكررة من
    فقرات مجاورة. الإطار حول كلمات الجملة وحدها في أسطرها."""
    nt = [x for x in norm(exact_text).split() if x and not x.isdigit()]
    m = len(nt)
    if m < 2:
        return []
    distinctive = {i for i, w in enumerate(nt) if len(w) >= 3 and w not in _COMMON}
    if not distinctive:
        distinctive = set(range(m))
    best = None  # (score, matched)
    for seq in _word_seqs(page):
        seq = [w for w in seq if norm(w[4]).replace(" ", "") and not norm(w[4]).replace(" ", "").isdigit()]
        if not seq:
            continue
        forms = [_word_forms(w[4]) for w in seq]
        for target in (nt, nt[::-1]):
            # sim[j][a]: قوة مطابقة كلمة الصفحة j لكلمة الجملة a
            sim = [[_sim_forms(tw, forms[j]) for tw in target] for j in range(len(seq))]
            # DP: أفضل محاذاة تنتهي عند (j,a) مع تتبع المسار؛ فجوة كلمة صفحة = -1.5، تخطي كلمة جملة = -3
            NEG = -1e9
            dp = [[NEG] * m for _ in range(len(seq))]
            parent = [[None] * m for _ in range(len(seq))]
            for j in range(len(seq)):
                for a in range(m):
                    if not sim[j][a]:
                        continue
                    wgt = (4.0 if (a if target is nt else m - 1 - a) in distinctive else 1.0) + sim[j][a]
                    cand, par = wgt, None
                    if a:
                        for pj in range(max(0, j - 4), j):
                            if dp[pj][a - 1] > NEG / 2:
                                v = dp[pj][a - 1] + wgt - 1.5 * (j - pj - 1)
                                if v > cand:
                                    cand, par = v, (pj, a - 1)
                        # تخطي كلمة جملة واحدة (اختلاف صياغة) بعقوبة
                        if a >= 2:
                            for pj in range(max(0, j - 4), j):
                                if dp[pj][a - 2] > NEG / 2:
                                    v = dp[pj][a - 2] + wgt - 3.0 - 1.5 * (j - pj - 1)
                                    if v > cand:
                                        cand, par = v, (pj, a - 2)
                    dp[j][a], parent[j][a] = cand, par
            # أفضل نهاية: تغطية كلمات مميزة عالية وامتداد ضيق وأسطر قليلة
            for j in range(len(seq)):
                for a in range(m):
                    if dp[j][a] <= NEG / 2:
                        continue
                    path, cur = [], (j, a)
                    while cur is not None:
                        path.append(cur)
                        cur = parent[cur[0]][cur[1]]
                    path.reverse()
                    hit_a = {(x[1] if target is nt else m - 1 - x[1]) for x in path}
                    dhits = len(hit_a & distinctive)
                    if dhits < max(2, int(len(distinctive) * 0.65 + 0.999)):
                        continue
                    if len(hit_a) < max(2, int(m * 0.55 + 0.999)):
                        continue
                    matched = [seq[x[0]] for x in path]
                    lines = len({round((w[1] + w[3]) / 2 / 8) for w in matched})  # أسطر بصرية لا مفاتيح استخراج
                    if lines > 3:
                        continue
                    span = path[-1][0] - path[0][0] + 1
                    score = dp[j][a] - 2.0 * max(0, span - len(path)) - 3.0 * (lines - 1)
                    if best is None or score > best[0]:
                        best = (score, matched)
    if best is None:
        return []
    matched = best[1]
    dwords = [nt[i] for i in distinctive]
    keep_lines = {round((w[1] + w[3]) / 2 / 8) for w in matched
                  if any(_sim_forms(dw, _word_forms(w[4])) for dw in dwords)}
    if keep_lines:
        matched = [w for w in matched if round((w[1] + w[3]) / 2 / 8) in keep_lines]
    rects = _rects_of_matched(page, _extend_to_sentence_end(page, matched))
    return rects or _rects_of_matched(page, matched)



_HL_BAD_START = {norm(w) for w in ("مع", "وعكسيا", "أما", "و", "ثم", "أو", "لكن", "عدم", "وثبات", "وتثبات", "في", "من", "إلى", "على")}
_HL_BAD_END = {norm(w) for w in ("هو", "هي", "أما", "أن", "إن", "إلى", "في", "من", "على", "و", "ثم", "أو", "يسمى", "يطلق")}

def _highlight_bad(hl, page_vocab=None, subject_tokens=None):
    """اقتباس مبتور/مشوه عموماً لأي مادة: قصير، يبدأ/ينتهي بأداة ربط، كلماته غائبة عن
    صفحات الكتاب (تشوه/انعكاس)، أو لا يحمل أي كلمة مميزة من موضوع السؤال."""
    words = (hl or "").split()
    if len(words) < 5:
        return True
    nw = [norm(w) for w in words]
    if nw[0] in _HL_BAD_START or nw[-1] in _HL_BAD_END:
        return True
    if page_vocab:
        content = [w for w in nw if len(w) >= 3 and w not in _COMMON]
        if content:
            absent = sum(1 for w in content if w not in page_vocab and w[::-1] not in page_vocab
                         and not any(w in v or v in w for v in page_vocab if abs(len(v)-len(w)) <= 2))
            if absent / len(content) > 0.45:
                return True
    if subject_tokens:
        subj = [t for t in subject_tokens if len(t) >= 3 and t not in _COMMON]
        if subj and not any(any(t in w or w in t for w in nw) for t in subj):
            return True
    return False

def _derive_best_highlight(doc, page_indices, query):
    """اشتقاق جملة التحديد من صفحات الكتاب نفسها (أي مادة): جرّب كل صفحة مرشحة،
    واختر الجملة الأعلى تغطية لموضوع السؤال والتي يُرسم حولها إطار ضيق فعلاً."""
    best = None
    for pi in page_indices:
        derived = _derive_highlight(doc[pi], query)
        if not derived or _highlight_bad(derived):
            continue
        rr = locate_rects(doc[pi], derived, query)
        if not rr:
            continue
        qt = [t for t in query_tokens(query) if len(t) >= 3 and t not in _COMMON]
        dn = norm(derived)
        hits = sum(1 for t in set(qt) if t in dn)
        markers = any(norm(m) in dn for m in ("يسمى", "يطلق", "يعرف", "ينص", "تنص", "يوصف", "هو", "هي", "عبارة"))
        score = hits * 10 + (5 if markers else 0) - abs(len(derived.split()) - 12) * 0.3
        if best is None or score > best[0]:
            best = (score, pi, derived, rr)
    return best[1:] if best else (None, "", [])

def _derive_highlight(page, query):
    """جملة التحديد من الصفحة نفسها لا من ذاكرة الموديل: نافذة كلمات متجاورة بترتيب
    القراءة (RTL) بأعلى تغطية لمصطلحات سؤال الطالب المميزة، مع مكافأة لعلامات
    التعريف (يُسمى/يوصف/ينص/هو) وعقوبة للعناوين القصيرة. تُستخدم عندما يكون
    EXACT_TEXT قصيراً أو مشوهاً (مثل «نظام مغلق وموزع») أو لا يطابق الصفحة."""
    qt = [t for t in query_tokens(query) if len(t) >= 3 and t not in _COMMON]
    if not qt:
        return ""
    seqs = _word_seqs(page)
    seq = seqs[0] if seqs else []
    words = [unicodedata.normalize("NFKC", w[4]) for w in seq]
    # طبقات نص عربية كثيرة معكوسة الحروف (ماظن=نظام): قارن بالصورتين
    nw = [{norm(w).replace(" ", ""), norm(w).replace(" ", "")[::-1]} for w in words]
    raw_nw = [norm(w).replace(" ", "") for w in words]
    reversed_page = sum(1 for f in raw_nw for t in qt if t in f[::-1] and t not in f) > \
        sum(1 for f in raw_nw for t in qt if t in f)
    markers = {norm(m) for m in ("يسمى", "ويسمى", "تسمى", "يطلق", "يعرف", "تعرف", "يوصف", "ينص", "وينص", "تنص", "هو", "هي", "عبارة", "يقصد")}
    best = None
    for i in range(len(words)):
        hits, seen = 0, set()
        for j in range(i, min(len(words), i + 18)):
            for t in qt:
                if t not in seen and any(len(f) >= 3 and (t in f or f in t) for f in nw[j]):
                    seen.add(t); hits += 1
            if j - i + 1 < 5:
                continue
            seg = words[i:j + 1]
            score = hits * 10 + 0.55 * min(len(seg), 14) - 0.8 * max(0, len(seg) - 14)
            if any(norm(w)[::-1] in markers or norm(w) in markers for w in seg):
                score += 9
            if len(seg) < 7:
                score -= 6          # عنوان قصير لا جملة تعريف
            # لا تمتد لجملة مجاورة: عاقب الكلمات قبل أول كلمة مميزة/علامة، وعبور نقطة نهاية جملة
            _first = next((k for k in range(i, j + 1)
                           if norm(words[k]) in markers or norm(words[k])[::-1] in markers
                           or any(len(f) >= 3 and (t in f or f in t) for t in qt for f in nw[k])), j)
            score -= 2.2 * (_first - i)
            if any(any(ch in words[k] for ch in ".؟؛") for k in range(i, j)):
                score -= 12
            if norm(seg[0]) in markers or any(len(f) >= 3 and (t in f or f in t) for t in qt for f in nw[i]):
                score += 4          # تبدأ بالمصطلح/علامة التعريف نفسه
            if best is None or score > best[0]:
                best = (score, " ".join(seg), hits, i, j)
    if not best or best[2] < max(1, min(2, len(set(qt)) // 2)):   # سؤال وصفي: كلمتان مميزتان تكفيان مع علامة تعريف
        return ""
    out = " ".join(w[::-1] for w in best[1].split()) if reversed_page else best[1]
    ws = out.split()
    # قصّ أي مقدمة من جملة مجاورة قبل أول كلمة مميزة من السؤال (إن بقيت جملة كاملة بعدها)
    for _i, _w in enumerate(ws):
        if _i >= 3 and len(ws) - _i >= 6 and any(t in norm(_w) or norm(_w) in t for t in qt if len(t) >= 3):
            ws = ws[_i:]
            break
    strong = {norm(m) for m in ("يسمى", "ويسمى", "تسمى", "يطلق", "يعرف", "يوصف", "ينص", "وينص", "تنص")}
    for i, w in enumerate(ws):
        if norm(w) in strong and len(ws) - i >= 4:
            ws = ws[i:]
            break
    if len(ws) < 11:   # أكمل الجملة من كلمات الصفحة التالية حتى لا تُقصّ عند اسم المصطلح
        extra = words[best[4] + 1:best[4] + 1 + (11 - len(ws))]
        if reversed_page:
            extra = [unicodedata.normalize("NFKC", w)[::-1] for w in extra]
        ws = ws + extra
    return " ".join(ws)


def _sequence_filter(matched, nt_all, nt):
    """يبقي فقط أطول تتابع من الكلمات المطابقة بترتيب قراءة الجملة نفسه (RTL:
    سطراً بعد سطر ومن اليمين)، فيسقط أي «النظام/كتلة» شاردة قبل بداية الجملة."""
    seq = sorted(matched, key=lambda w: (round((w[1] + w[3]) / 2 / 8), -w[0]))
    m = len(nt_all)
    def hit(w, tw):
        v = _sim_forms(tw, _word_forms(w[4]))
        return v == 2 or (tw in nt and v >= 1)
    # dp[j][a] أطول تتابع ينتهي عند كلمة j مطابقة لكلمة الجملة a
    dp = [[0] * m for _ in seq]
    parent = [[None] * m for _ in seq]
    for j, w in enumerate(seq):
        for a in range(m):
            if not hit(w, nt_all[a]):
                continue
            best, par = 1, None
            if a:
                for pj in range(j):
                    for pa in range(a):
                        if dp[pj][pa] and dp[pj][pa] + 1 > best:
                            best, par = dp[pj][pa] + 1, (pj, pa)
            dp[j][a], parent[j][a] = best, par
    best_end, best_val = None, 0
    for j in range(len(seq)):
        for a in range(m):
            if dp[j][a] > best_val:
                best_val, best_end = dp[j][a], (j, a)
    if not best_end or best_val < 2:
        return []
    out, cur = [], best_end
    while cur is not None:
        out.append(seq[cur[0]])
        cur = parent[cur[0]][cur[1]]
    return out[::-1]


def _validated_box_rects(page, rects, highlight=""):
    """BOXES احتياط أخير: لا يُرسم الصندوق كما هو أبداً؛ تُستخرج منه فقط الكلمات
    المطابقة لجملة الإجابة، ثم إطار ضيق بحدود تلك الكلمات وحدها لكل سطر بصري.
    صندوق بلا كلمات مميزة من الجملة أو ضخم كفقرة مرفوض."""
    page_rect = page.rect
    words = page_words(page)
    if not words or not highlight:
        return []
    nt_all = [x for x in norm(_trim_exact(highlight)).split() if x and not x.isdigit()]
    nt = [x for x in nt_all if len(x) >= 3 and x not in _COMMON]
    if not nt:
        return []
    matched, seen = [], set()
    for r in rects or []:
        r = fitz.Rect(r) & page_rect
        if r.is_empty or r.width < 4 or r.height < 4:
            continue
        if r.height > page_rect.height * 0.12 or r.width > page_rect.width * 0.98:
            continue
        inside = [w for w in words
                  if r.x0 - 2 <= (w[0] + w[2]) / 2 <= r.x1 + 2
                  and r.y0 - 2 <= (w[1] + w[3]) / 2 <= r.y1 + 2]
        if len(inside) > 40:
            continue
        for w in inside:
            if w in seen:
                continue
            # مطابقة حرفية للكلمات الشائعة/القصيرة، وتقريبية للمميزة فقط
            if any(_sim_forms(tw, _word_forms(w[4])) == 2
                   or (tw in nt and _sim_forms(tw, _word_forms(w[4])) >= 1) for tw in nt_all):
                matched.append(w)
                seen.add(w)
    if len(matched) < 2 or len(matched) > 24:
        return []
    if not any(_sim_forms(tw, _word_forms(w[4])) for w in matched for tw in nt):
        return []
    matched = _sequence_filter(matched, nt_all, nt)
    if len(matched) < 2:
        return []
    return _tight_rects(page, matched)


# ═════════════════════════ الذكاء الاصطناعي ═════════════════════════
def _is_transient(e) -> bool:
    code = getattr(e, "code", None) or getattr(e, "status_code", None)
    if code in (408, 429, 500, 502, 503, 504, 529):
        return True
    text = f"{type(e).__name__} {e}".lower()
    return any(k in text for k in ("timeout", "timed out", "unavailable", "overloaded", "connection", "deadline"))


def call_claude(pages, instructions, max_tokens, model=None):
    content = []
    for p in pages:
        if p.get("text") is not None:
            content.append({"type": "text", "text": f"{p['label']}\n{p['text']}"})
        else:
            content.append({"type": "text", "text": p["label"]})
            content.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                         "data": base64.b64encode(p["jpeg"]).decode()}})
    content.append({"type": "text", "text": instructions})
    resp = client.messages.create(model=model or CLAUDE_MODEL, max_tokens=max_tokens,
                                  messages=[{"role": "user", "content": content}])
    return "".join(b.text for b in resp.content if b.type == "text").strip()


def call_gemini(model, pages, instructions, max_tokens, think_level="low"):
    contents = []
    for p in pages:
        contents.append(p["label"])
        contents.append(p["text"] if p.get("text") is not None
                        else types.Part.from_bytes(data=p["jpeg"], mime_type="image/jpeg"))
    contents.append(instructions)
    legacy = model.startswith("gemini-2")
    # في سلسلة Gemini 3 يُحسب "التفكير" من حد المخرجات، فنزيد الحد حتى لا يُقطع الجواب
    limit = max_tokens + (0 if legacy else 1500)

    def go(think):
        cfg = {"max_output_tokens": limit}
        if legacy:
            cfg["temperature"] = 0.2
        if think is not None:
            cfg["thinking_config"] = think
        r = gemini_client.models.generate_content(model=model, contents=contents,
                                                  config=types.GenerateContentConfig(**cfg))
        return (r.text or "").strip()

    try:
        return go(_think_cfg(model, think_level))
    except Exception as e:
        if "think" in str(e).lower():       # بعض الموديلات لا تدعم إعداد التفكير
            return go(None)
        raise


LAST_AI_ERRORS = []


def _note_ai_error(provider, model, e):
    LAST_AI_ERRORS.append(f"{provider}/{model}: {type(e).__name__}: {str(e)[:160]}")
    del LAST_AI_ERRORS[:-10]


def run_models(pages, make_instructions, prefer=None, max_tokens=600, hedge=HEDGE_SECONDS, hard=False):
    """يشغّل الموديل الأول؛ إذا تأخر أكثر من `hedge` ثانية يطلق الموديل التالي بالتوازي
    ويأخذ أول رد صالح. هذا يلغي انتظار المهلة الطويلة عند بطء مزوّد واحد."""
    attempts = []
    if client:
        attempts.append(("claude", CLAUDE_MODEL))
    if gemini_client:
        attempts += [("gemini", m) for m in GEMINI_MODELS]
    if client:
        attempts += [("claude", m) for m in CLAUDE_FALLBACKS]
    if prefer == "gemini":
        attempts.sort(key=lambda a: 0 if a[0] == "gemini" else 1)
    if hard and gemini_client:
        # مسألة/مقارنة/جدول: قدّم أقوى موديل Gemini متاح فعلياً في القائمة (pro إن وُجد)؛
        # لا نخترع أسماء موديلات، الترتيب من القائمة المكتشفة/المضبوطة فقط.
        gem = [a for a in attempts if a[0] == "gemini"]
        pro = [a for a in gem if "-pro" in a[1]]
        if pro:
            attempts = pro + [a for a in attempts if a not in pro]
    if not attempts:
        raise AIUnavailable("لم يتم ضبط مفتاح: أضف ANTHROPIC_API_KEY أو GEMINI_API_KEY في إعدادات Render.",
                            status=500, retry=False)

    errs = []

    def one(provider, model):
        instructions = make_instructions(provider)
        for i in range(2):
            try:
                raw = (call_claude(pages, instructions, max_tokens, model) if provider == "claude"
                       else call_gemini(model, pages, instructions, max_tokens, "low"))
                return (raw, provider) if raw else None
            except Exception as e:
                print(f"[AI] {provider}/{model} attempt {i + 1}: {type(e).__name__}: {str(e)[:200]}")
                _note_ai_error(provider, model, e)
                errs.append(f"{provider}/{model}: {type(e).__name__}: {str(e)[:140]}")
                if i == 0 and _is_transient(e):
                    time.sleep(0.4)   # إعادة سريعة واحدة عند خطأ عابر
                    continue
                return None
        return None

    ex = ThreadPoolExecutor(max_workers=len(attempts))
    pending, nxt, result = set(), 0, None
    try:
        while result is None and (pending or nxt < len(attempts)):
            if not pending:
                pending.add(ex.submit(one, *attempts[nxt]))
                nxt += 1
            can_hedge = nxt < len(attempts) and nxt < 2   # hedge واحد فقط
            done, _ = wait(pending, timeout=hedge if can_hedge else None, return_when=FIRST_COMPLETED)
            if not done:                       # تأخر الأول: أطلق الثاني بالتوازي مرة واحدة
                pending.add(ex.submit(one, *attempts[nxt]))
                nxt += 1
                continue
            for f in done:
                pending.discard(f)
                r = f.result()
                if r:
                    result = r
                    break
    finally:
        ex.shutdown(wait=False)
    if result:
        return result
    raise AIUnavailable("تعذّر الوصول للذكاء الاصطناعي الآن. أعد المحاولة بعد لحظات.",
                        detail=" | ".join(errs)[:900] or None)


_ANSWER_FIX = [
    ("ينوّص", "ينص"), ("ينوص", "ينص"), ("ينوّص", "ينص"),
    ("تجتمع الشمس", "تكون الشمس"), ("تجتمع الشمس في", "تكون الشمس في"),
    ("إحدى بؤرتي", "إحدى البؤرتين"), ("احدى بؤرتي", "إحدى البؤرتين"),
    ("في إحدى بؤرتين", "في إحدى البؤرتين"), ("إهليجية", "إهليليجية"),
    ("مجموع زخواص", "مجموع زخم"), ("زخواص الأجسام", "زخم الأجسام"), ("زخواص", "زخم"),
    ("ماهو", "ما هو"), ("ماهي", "ما هي"), ("القيصفحة", "القياس"),
    ("ثابتا قبل", "ثابتًا قبل"), ("يبقى ثابتا", "يبقى ثابتًا"), ("ثابتا ما لم", "ثابتًا ما لم"),
    ("لكوكبن", "لكوكبين"), ("كوكبن", "كوكبين"), ("وثباث", "وثابت"), ("ثباث", "ثابت"),
    ("لا تكتسب كتلته", "لا يكتسب كتلة"), ("موزع", "معزول"),
    ("الجذب الكونيي", "الجذب الكوني"), ("الزخن", "الزخم"), ("الكتله", "الكتلة"),
    ("الخارجية تهمل", "الخارجية تُهمَل"), ("تهمل لعدم", "تُهمَل لعدم"), ("تهمل", "تُهمَل"),
    ("تساوي صفرا", "تساوي صفرًا"), ("محتفظا", "محتفظًا"), ("محفوظا", "محفوظًا"), ("مساويا", "مساويًا"), ("ثابتا.", "ثابتًا."), ("صفرا.", "صفرًا."),
    ("استكتاب", "اكتساب"), ("إفقاد", "فقدان"), ("وتثبات", "وثابت"), ("كتلتا", "كتلة"),
    ("مقدارا ثابتا", "مقدارًا ثابتًا"), ("مضروبا في", "مضروبًا في"),
    ("بين دوري كوكبين", "بين الزمنين الدوريين لأي كوكبين"),
    ("p_{\\text{initial}} = p_{\\text{final}}", "p_i = p_f"),
    ("عىل", "على"), ("البالستيدات", "البلاستيدات"), ("بالستيدات", "بلاستيدات"),
    ("بالزمي", "بلازمي"), ("عكسييا", "عكسيًا"), ("طردييا", "طرديًا"),
    ("p_{\\text{initial}}=p_{\\text{final}}", "p_i=p_f"),
    ("محفوطا", "محفوظًا"), ("محفوطاً", "محفوظًا"), ("التفاعالت", "التفاعلات"),
    ("يثمثل", "يمثل"), ("وضوحا", "وضوحًا"), ("محيطها الخارجي", "محيطه الخارجي"),
]


def fix_answer_spelling(text):
    """تصحيح محلي لأشهر تشوهات الموديل الإملائية + حذف تشكيل مخترع، دون مس نص صحيح."""
    if not text:
        return text
    out = _DIAC.sub("", text)
    for wrong, right in _ANSWER_FIX:
        out = out.replace(wrong, right)
    # فصل الأسطر الملتصقة: «وحدة القيصفحة» وأمثالها لا تظهر أبداً
    out = out.replace("وحدة القيصفحة", "وحدة القياس")
    out = re.sub(r"(وحدة القياس\s*:[^\n]*?)(صفحة رقم)", r"\1\n\2", out)
    out = re.sub(r"([^\n])(وحدة القياس\s*:)", r"\1\n\2", out)
    out = re.sub(r"([^\n])(صفحة رقم\s*\d)", r"\1\n\2", out)
    out = re.sub(r"(القانون بالرموز\s*:)\s*(\$\$)", r"\1\n\2", out)
    out = re.sub(r"(وحدة القياس\s*:)\s*\n\s*(لا توجد وحدة)", r"\1 \2", out)
    out = re.sub(r"(صفحة رقم\s*:)\s*\n\s*(\d+)", r"صفحة رقم \2", out)
    # تشوه طبقة نص: «ال» منفصلة قبل فعل = «لا» (ال يتغير/وال يفقدها)
    out = re.sub(r"(?<![\u0621-\u064A])وال (?=[يت])", "ولا ", out)
    out = re.sub(r"(?<![\u0621-\u064A])ال (?=[يت])", "لا ", out)
    out = out.replace("لألي", "لأي")
    out = re.sub(r"(?<![\u0621-\u064A])ألي(?![\u0621-\u064A])", "لأي", out)
    out = re.sub(r"(?<![\u0621-\u064A])(و?)(ثابتا|نظاما|مغلقا|معزولا|محفوظا|محتفظا|مقدارا|مضروبا|مساويا|عكسيا|طرديا|وفقا|تماما|أيضا|جدا)(?![\u0621-\u064A])",
                 lambda m: m.group(1) + m.group(2)[:-1] + "ًا", out)
    out = re.sub(r"([\u0621-\u064A])\1ا(?![\u0621-\u064A])", lambda m: m.group(1) + "ًا", out)  # مقداررا/ثابتتا
    out = out.replace("صف را", "صفرًا").replace("تساوي صفرًاا", "تساوي صفرًا")
    out = re.sub(r"(?<![\u0621-\u064A])وتوم(?![\u0621-\u064A])", "وتقوم", out)
    out = re.sub(r"(كتلة[^.\n]{0,40}?)ثابتًا", r"\1ثابتة", out)
    out = out.replace("ثابتة وثابتة المقدار", "ثابتة المقدار")
    # وحدة متناقضة/مشوهة: الوحدة الصريحة الصحيحة تغلب «لا توجد وحدة»، وأي سطر وحدة
    # فيه كلمات وصفية (مذكورة/صريحة/غير) أو تكرار «قياس» ليس وحدة فيُستبدل بالصياغة المعتمدة
    _explicit_unit = None
    for _pat in (r"(?:وحدة قياس\S*|وحدت\S*)\s+(?:هي\s+)?\(?([^\n.،()]{2,45})\)?",
                 r"وحدة القياس\s*:\s*([^\n.،]{2,45})"):
        _um2 = re.search(_pat, out)
        if _um2:
            _cand = _um2.group(1).strip(" .،:()")
            if _cand and not any(k in _cand for k in ("لا توجد", "مذكورة", "غير", "صريحة", "قياس")):
                _explicit_unit = _cand
                break
    out = re.sub(r"وحدة القياس:\s*[^\n]*(?:مذكورة|صريحة|غير مذكور|قياس\s+\S*\s*قياس)[^\n]*",
                 "وحدة القياس: لا توجد وحدة", out)
    if _explicit_unit:
        out = re.sub(r"وحدة القياس:\s*لا توجد وحدة", lambda m: "وحدة القياس: " + _explicit_unit, out)
    # قيمة علمية بصيغة عادية ^ تصبح رياضية كالكتاب (خارج $$ فقط)
    def _sci(m):
        return "$$" + m.group(1) + r" \times 10^{" + m.group(2) + "}$$"
    out = re.sub(r"(?<!\$)(\d+(?:\.\d+)?)\s*[×x]\s*10\s*\^\s*(-?\d+)", _sci, out)
    out = out.replace("وويرمز", "ويرمز").replace("ووحدة", "ووحدة")
    # كسور كالكتاب: (A/B) داخل معادلة تصبح كسراً فوق/تحت لا شرطة بسطر واحد
    def _frac(m):
        inner = re.sub(r"\(\s*([A-Za-z0-9_]+)\s*/\s*([A-Za-z0-9_]+)\s*\)",
                       r"\\left(\\frac{\1}{\2}\\right)", m.group(1))
        return "$$" + inner + "$$"
    out = re.sub(r"\$\$(.+?)\$\$", _frac, out, flags=re.S)
    # لا تكرار لرقم الصفحة: قوس داخلي + سطر أخير = السطر الأخير وحده
    if re.search(r"(?m)^صفحة رقم\s*:?\s*\d+", out):
        out = re.sub(r"\s*\(صفحة\s*\d+\)", "", out)
        out = re.sub(r"[،,]\s*صفحة\s*\d+\s*(?=\n|$)", "", out)
        out = re.sub(r"\s+صفحة\s*\d+\.(?=\n)", ".", out)
    out = re.sub(r"[،,]\s*\n(?=صفحة رقم)", "\n", out)
    out = out.replace("،.", ".").replace("صفرا،", "صفرًا،").replace("صفرا\n", "صفرًا\n")
    out = re.sub(r"\s+(?:في|من|إلى|على)\s*\n(?=صفحة رقم)", "\n", out)
    _pm = re.search(r"(?m)^صفحة رقم\s*:?\s*\d+\.?\s*$", out)
    if _pm and _pm.end() < len(out.rstrip()):
        _pline = _pm.group(0).strip()
        out = (out[:_pm.start()] + out[_pm.end():]).rstrip() + "\n" + _pline
    out = re.sub(r"وحدة القياس:\s*(?:\n\s*)?صفحة رقم\s*(\d+)\s*قياس",
                 r"وحدة القياس: لا توجد وحدة\nصفحة رقم \1", out)
    out = re.sub(r"وحدة القياس:\s*\n(?=صفحة رقم)", "وحدة القياس: لا توجد وحدة\n", out)
    _plines = list(re.finditer(r"(?m)^صفحة رقم\s*:?\s*\d+\.?\s*$", out))
    if len(_plines) > 1:
        for _m in reversed(_plines[:-1]):
            out = out[:_m.start()] + out[_m.end():].lstrip("\n")
    out = out.replace("يظل ثابتة", "تظل ثابتة").replace("نظرًا", "نظرًا").replace("نظرا ", "نظرًا ")
    out = re.sub(r"\n{3,}", "\n\n", out)
    return out


def parse_reply(raw, page_indices):
    first = re.search(r"(?m)^\s*(PAGE|PRINTED_PAGE|BOXES|EXACT_TEXT)\s*:", raw)
    answer = fix_answer_spelling((raw[:first.start()] if first else raw).strip().replace("**", "").replace("__", ""))
    page_idx = page_indices[0]
    m = re.search(r"(?m)^\s*PAGE\s*:\s*(\d+)", raw)
    if m:
        # PAGE: 0 يعني سؤال توضيح أو معلومة غير موجودة بالكتاب: لا تعرض أي صفحة
        page_idx = int(m.group(1)) - 1 if (int(m.group(1)) - 1) in page_indices else None
    printed = None
    m = re.search(r"(?m)^\s*PRINTED_PAGE\s*:\s*(\d+)", raw)
    if m and int(m.group(1)) > 0:
        printed = int(m.group(1))
    boxes = []
    m = re.search(r"(?m)^\s*BOXES\s*:\s*(\[.*\])\s*$", raw)
    if m:
        try:
            boxes = [b for b in json.loads(m.group(1)) if isinstance(b, list) and len(b) == 4]
        except Exception:
            boxes = []
    highlight = ""
    m = re.search(r"(?m)^\s*EXACT_TEXT\s*:\s*(.+)$", raw)
    if m:
        highlight = fix_answer_spelling(m.group(1).strip(" \"'«»"))
        # الاقتباس نص عربي من الكتاب أبداً لا معادلة LaTeX خام تظهر للطالب
        if "\\frac" in highlight or "$$" in highlight or not re.search(r"[\u0621-\u064A]{3}", highlight):
            highlight = ""
    return answer, page_idx, printed, boxes, highlight


def to_pixel_boxes(boxes, provider, w, h):
    out, pad = [], 3
    for box in boxes:
        try:
            v = [float(n) for n in box]
        except Exception:
            continue
        if provider == "gemini":
            x0, y0, x1, y1 = v[1] / 1000 * w, v[0] / 1000 * h, v[3] / 1000 * w, v[2] / 1000 * h
        else:
            x0, y0, x1, y1 = v
        out.append([x0 - pad, y0 - pad, x1 + pad, y1 + pad])
    return out


TAIL = ("افهم قصد الطالب أولاً ثم أجب:\n"
        "0) قد يكتب الطالب بلهجة عامية أو بصياغة مختصرة أو بأخطاء إملائية، مثل (ايش هو حفظ الكتله) أو (عطني قانون الزخم). "
        "افهم المقصود بنفسك وحوّله داخلياً إلى مصطلحات الكتاب الفصحى، ولا تطلب منه إعادة الصياغة ولا تصحح له لغته. "
        "ثم صنّف طلبه داخلياً إلى نوع واحد: تعريف، قانون، مسألة حسابية، مقارنة، جدول قوانين، سؤال اختبار، تلخيص، أو شرح مثال، "
        "وأجب بالشكل المناسب لنوعه كما في القواعد التالية. افهمها وهي طايرة كما في الأمثلة التالية "
        "(الأمثلة لطريقة الفهم فقط، لا تنقل أي معلومة منها؛ مصدر المعلومة هو الكتاب المرفق وحده):\n"
        "أي مادة (فيزياء/أحياء/كيمياء/رياضيات/غيرها) وأي صياغة: طبّق نفس الفهم، لا تعتمد على أمثلة بعينها.\n"
        "«ايش هو قانون حفظ الكتله» وأمثاله في أي مادة = اسم قد لا يوجد بهذا اللفظ في الكتاب: ابدأ صراحة بأن الاسم غير موجود بهذا الاسم/بنص صريح، ثم اشرح المعنى المقصود نفسه مستنداً لأقرب نص بالكتاب دون ادعاء أن الكتاب يسميه بهذا الاسم، ولا تكتفِ بتعريف مصطلح قريب وحده.\n"
        "«عطني قانون الزخن»/«قانون التمثيل الضويي» = قانون المصطلح المقصود رغم الخطأ الإملائي: الاسم ونص القانون بالكلمات والقانون بالرموز كما في الكتاب ووحدة القياس ورقم الصفحة.\n"
        "«ماهو X» و«تعريف X» و«ايش هو X» و«وش يعني X» و«X وشو» و«X؟» كلها طلب تعريف واحد لنفس المصطلح في أي مادة؛ لا تختلف إجابتك باختلاف الصياغة، وإذا كان X ثابتاً/كمية لها قيمة ورمز ووحدة فاذكرها مع التعريف.\n"
        "«الثابت حق كذا كم»/«العضيه اللي تصنع الطاقه وش اسمها» = سؤال وصفي/عامي: استنتج المصطلح من الوصف وصفحات الكتاب، واذكر اسمه كما في الكتاب وقيمته/تعريفه.\n"
        "«الزخم يضيع ولا لا» وأمثاله = سؤال نعم/لا عن الثبات: ابدأ بالحكم الصريح ثم الشرط ونص الكتاب.\n"
        "مسألة بأرقام بأي مادة = معطيات وقانون وخطوات وناتج بوحدته. «وش الفرق بين X وY» = مقارنة في جدول نصي من الكتاب فقط.\n"
        "«جدول قوانين الفصل ذا» = جدول بالأعمدة الأربعة: اسم القانون، القانون بالرموز، وحدة القياس، رقم الصفحة.\n"
        "«اختبرني بالطاقه» = سؤال اختبار نسخ ولصق مع خياراته أ) ب) ج) د) داخل كتلة واحدة.\n"
        "«والمثال؟» أو «كمل» أو «ذي ليش؟» = تابع لآخر سؤال وجواب في السياق: اشرح مثال ذلك الدرس أو سببه من الكتاب.\n"
        "«ليش؟» بلا سياق سابق وبلا موضوع = لا تخمّن؛ اسأل توضيحاً واحداً قصيراً بخيارين واضحين.\n"
        "1) اقرأ كل الصفحات المرفقة أولاً، واختر الصفحة التي فيها الإجابة الفعلية (تعريف أو نص قانون أو شرح أو حل). "
        "تجاهل صفحات الأهداف والمفردات والفهارس وصفحات التقويم والتدريبات والأسئلة إذا وُجد شرح أو تعريف أو نص قانون في صفحة أخرى؛ "
        "عند سؤال تعريف/قانون اختر صفحة الشرح نفسها لا صفحة تقويم تذكر الاسم في سؤال، وEXACT_TEXT من جملة الشرح لا من سؤال تقويم.\n"
        "2) أجب من الكتاب المرفق فقط: لا تخترع معلومة ولا تعريفاً ولا قانوناً ولا رقم صفحة، "
        "ولا تنسب إلى الكتاب أي كلام غير موجود بنص صريح في الصفحات المرفقة. "
        "إذا وُجدت الإجابة في الكتاب فاذكر رقم الصفحة المطبوع على الصفحة نفسها داخل إجابتك بصيغة (صفحة كذا)، "
        "وإذا لم يظهر الرقم المطبوع فلا تخمّنه واكتب PRINTED_PAGE: 0 في الأسطر الأخيرة.\n"
        "3) أشكال الإجابة بحسب نوع الطلب: "
        "التعريف: ابدأ بتعريف الكتاب القصير كما هو ثم اشرحه بجملة أو جملتين مبسطتين. "
        "القانون: اكتب اسم القانون ثم القانون بالرموز كما ورد في الكتاب تماماً ثم وحدة القياس ثم رقم الصفحة، واشرح معنى كل رمز باختصار إن ظهر في الكتاب. "
        "المسألة الحسابية: اعرض المعطيات والقانون المستخدم ثم خطوات الحل مرتبة خطوة خطوة، واختم بالناتج النهائي مع وحدة القياس. "
        "المقارنة: اعرضها في جدول نصي، كل وجه مقارنة في سطر مستقل والأعمدة مفصولة بعلامة |، ولا تضف وجهاً غير موجود في الكتاب. "
        "جدول القوانين: بأعمدة مرتبة بهذا الترتيب: اسم القانون، القانون بالرموز، وحدة القياس، رقم الصفحة؛ كل قانون في سطر مستقل والأعمدة مفصولة بعلامة |، "
        "والقانون بالرموز كما ورد في الكتاب تماماً، وإذا لم توجد وحدة قياس فاكتب في خانة الوحدة: لا توجد وحدة، ولا تضف قانوناً غير موجود في الصفحات المرفقة. "
        "سؤال الاختبار أو الاختيار من متعدد: اكتبه بصيغة قابلة للنسخ واللصق، السؤال وخياراته كلها داخل كتلة نصية واحدة متصلة، "
        "كل خيار في سطر مستقل مرقماً بأ) ب) ج) د)، ولا تكتب الإجابة الصحيحة داخل الكتلة نفسها إلا إذا طلبها الطالب صراحة. "
        "التلخيص: نقاط قصيرة مرتبة من الكتاب فقط دون أي معلومة من خارجه. "
        "شرح المثال: اشرح مثال الكتاب نفسه خطوة خطوة بنفس أرقامه، ولا تخترع مثالاً جديداً بأرقام من عندك. "
        "وفي كل الأنواع ابدأ بالجواب المباشر الدقيق قبل الشرح. تنبيهات دقة عامة لأي مادة: لا تخلط بين مصطلحين متقاربين في جواب واحد (عرّف المطلوب وحده كما في الكتاب، والمقارنة وحدها تذكر الطرفين)؛ وأي ثابت/كمية اذكر رمزها وقيمتها ووحدتها كما في الكتاب لا تعريفاً عاماً؛ وأي قانون اكتب نصه بالكلمات أولاً (ينص... على أن...) ثم القانون بالرموز ثم الوحدة ثم الصفحة، ولا تكتفِ بالمعادلة وحدها.\n"
        "4) التزم بنص الكتاب ومصطلحاته العلمية عند الاقتباس، واجعل EXACT_TEXT جملة عربية منسوخة حرفياً من الكتاب كما هي، لا معادلة ولا LaTeX أبداً (المعادلة تظهر في الإجابة فقط بصيغة $$...$$)، "
        "بدون إعادة صياغة أو تغيير أي كلمة أو رقم أو رمز فيه.\n"
        "5) إذا كان طلب الطالب غامضاً جداً بحيث لا يمكن فهم مقصوده ولا تصنيفه (كلمة واحدة مبهمة أو طلب ناقص لا يحدد موضوعاً)، "
        "فلا تخمّن ولا تخترع صفحة؛ اسأله سؤال توضيح واحداً قصيراً فقط يعرض عليه خيارين واضحين إن أمكن، "
        "واجعل PAGE: 0 وPRINTED_PAGE: 0 واترك EXACT_TEXT فارغاً. أما إذا أمكن فهم المقصود ولو بصياغة عامية فأجب مباشرة دون سؤال توضيح.\n"
        "6) قبل الحكم بعدم الوجود ابحث بكل مرادفات المصطلح وصيغه ورمزه ووصفه في كل الصفحات المرفقة؛ إذا وُجد المعنى بأي صياغة فأجب من الكتاب مع الصفحة والتحديد ولا تقل غير موجود. إذا سأل الطالب عن مصطلح أو قانون أو اسم غير موجود بنص صريح بهذا الاسم في الصفحات المرفقة، لكن معناه أو أقرب نص له موجود فيها: "
        "ابدأ أول سطر صراحة بأن هذا الاسم غير موجود بنص صريح في الكتاب (اذكر الاسم كما سأل عنه الطالب)، ثم اشرح المعنى المقصود نفسه بوضوح "
        "مستنداً إلى أقرب نص في الكتاب مع رقم صفحته المطبوع، دون ادعاء أن الكتاب يسميه بهذا الاسم، ودون الاكتفاء بتعريف مصطلح آخر قريب؛ "
        "فالطالب يريد معنى ما سأل عنه لا تعريف غيره. وفي هذه الحالة اجعل PAGE وPRINTED_PAGE لصفحة أقرب نص، وEXACT_TEXT جملته الحرفية. "
        "أما إذا لم تجد لا الاسم ولا معناه ولا أقرب نص له في الصفحات المرفقة فابدأ أول سطر بعبارة صريحة: "
        "(هذه المعلومة غير موجودة بنص صريح في صفحات الكتاب المرفقة)، ثم أجب باختصار من معرفتك العامة مع عبارة (من خارج الكتاب)، "
        "واجعل PAGE: 0 وPRINTED_PAGE: 0 واترك EXACT_TEXT فارغاً، ولا تذكر أي رقم صفحة.\n"
        "7) اكتب نصاً عادياً بدون Markdown وبالعربية الفصحى المبسطة، وباختصار صارم: جواب مباشر صحيح في جملة أو جملتين أولاً، ثم شرح قصير عند الحاجة فقط، بلا حشو ولا تكرار ولا مقدمات؛ لا تتجاوز خمس جمل في التعريفات والقوانين.\n"
        "8) قبل الإرسال تحقق صامتاً من ثلاثة أشياء وأصلح أي خلل: (أ) جوابك عن المصطلح الذي سأل عنه الطالب نفسه لا عن مصطلح قريب منه، ولا تخلط بين مصطلحين في جواب واحد؛ "
        "(ب) EXACT_TEXT جملة واحدة فقط من الكتاب تحتوي الإجابة نفسها، لا فقرة ولا جملة مجاورة؛ (ج) رقم الصفحة هو صفحة تلك الجملة نفسها. إذا لم تستطع التحقق فلا تخمّن: قل صراحة ما لم تجده.\n"
        "9) راجع إجابتك وEXACT_TEXT إملائياً كلمة كلمة قبل الإرسال: لا تشكيل مخترع ولا حروف زائدة ولا كلمات مشوهة؛ "
        "اكتب أسماء القوانين والمصطلحات كما في الكتاب تماماً دون تشويه أي كلمة، واكتب ما هو بمسافة لا ماهو. EXACT_TEXT منسوخ حرفياً دون أي تغيير.\n"
        "10) القانون بالرموز يُكتب بصيغة LaTeX بين $$...$$ في سطر مستقل، بنفس شكل الكتاب تماماً: كسور فوق وتحت بـ\\frac، "
        "أسس علوية صغيرة بـ^، ورموز سفلية صغيرة بـ_، مثال: $$\\left(\\frac{T_A}{T_B}\\right)^2=\\left(\\frac{r_A}{r_B}\\right)^3$$ "
        "ولا تكتب القانون أبداً بسطر واحد بعلامات ^ أو / خارج LaTeX مثل (TA/TB)^2. في جدول القوانين ضع القانون داخل الخلية بصيغة $...$ بنفس الطريقة. "
        "واكتب كلاً من (القانون بالرموز) والمعادلة و(وحدة القياس: ...) و(صفحة رقم ...) في أسطر مستقلة منفصلة، لا تلصقها ببعضها أبداً.\n"
        "بعد الإجابة أضف الأسطر التالية بالضبط، كل واحد في سطر مستقل:\n")


def _ref_block(ref):
    return (f"مرجع من بحث الإنترنت (للاسترشاد والتحقق فقط، والأولوية لما هو مكتوب في الكتاب): {ref}\n" if ref else "")


def text_instructions(query, ref="", history=""):
    return (f"أنت معلم خبير ودقيق في المناهج الدراسية. سؤال الطالب: '{query}'.\n" + _ctx_block(query, history) + _ref_block(ref) +
            "المرفق نصوص صفحات من الكتاب، وكل صفحة بعنوان يبيّن رقمها.\n" + TAIL +
            "PAGE: رقم الصفحة كما في عنوانها (أو 0 إذا لم تجد الإجابة في الصفحات)\n"
            "PRINTED_PAGE: الرقم المطبوع على الصفحة إن ظهر في نصها، وإلا 0\n"
            "EXACT_TEXT: جملة واحدة قصيرة فقط (حتى 24 كلمة) من الكتاب تحتوي الإجابة مباشرة، لا فقرة كاملة ولا سطراً مجاوراً، منسوخة حرفياً من النص كما هي بدون أي تغيير (اتركه فارغاً إذا PAGE: 0)")


def image_instructions(query, provider, ref="", history=""):
    if provider == "gemini":
        boxes = ("BOXES: مصفوفة JSON من المستطيلات [ymin,xmin,ymax,xmax] بإحداثيات من 0 إلى 1000 على صورة تلك الصفحة، "
                 "مستطيل واحد لكل سطر من سطور جملة الإجابة فقط (لا الفقرة كلها)، مثال: [[300,150,330,700]]. إذا لم تجد اكتب []\n")
    else:
        boxes = ("BOXES: مصفوفة JSON من المستطيلات [x0,y0,x1,y1] بالبكسل على صورة تلك الصفحة (0,0 أعلى اليسار)، "
                 "مستطيل واحد لكل سطر من سطور جملة الإجابة فقط (لا الفقرة كلها)، مثال: [[80,300,500,324]]. إذا لم تجد اكتب []\n")
    return (f"أنت معلم خبير ودقيق في المناهج الدراسية. سؤال الطالب: '{query}'.\n" + _ctx_block(query, history) + _ref_block(ref) +
            "المرفق صفحات من الكتاب (صور أو نصوص)، وكل صفحة بعنوان يبيّن رقمها.\n" + TAIL +
            "PAGE: رقم الصفحة المرفقة كما في عنوانها (أو 0)\n"
            "PRINTED_PAGE: الرقم المطبوع على الصفحة نفسها (غالباً أسفلها) أو 0\n" + boxes +
            "EXACT_TEXT: جملة واحدة قصيرة فقط (حتى 24 كلمة) من الكتاب تحتوي الإجابة مباشرة، لا فقرة كاملة ولا سطراً مجاوراً، منسوخة حرفياً كما هي بدون أي تغيير (اتركه فارغاً إذا PAGE: 0)")


def render_jpeg(page, dpi, max_side=1600, quality=75, max_bytes=3_500_000):
    """يرسم الصفحة JPEG بحجم آمن للموديل (أقصى ضلع 1600 بكسل وأقل من 3.5MB).
    الملفات المحوّلة من صور تكون صفحتها ضخمة، والموديل يرفض الصور الكبيرة."""
    r = page.rect
    side = max(r.width, r.height) or 1
    z = min(dpi / 72.0, max_side / side)
    q = quality
    while True:
        pix = page.get_pixmap(matrix=fitz.Matrix(z, z))
        jpg = pix.tobytes("jpeg", jpg_quality=q)
        if len(jpg) <= max_bytes or z < 0.2:
            return jpg, pix.width, pix.height, z
        if q > 50:
            q -= 15
        else:
            z *= 0.75


def _merge_rects(rects, page_rect):
    """يدمج المستطيلات المتداخلة/المتقاربة على نفس السطر حتى لا تظهر خطوطاً مخططة كالباركود."""
    rs = []
    for r in rects or []:
        r = fitz.Rect(r) & page_rect
        if not r.is_empty and r.width > 2 and r.height > 2:
            rs.append(r)
    rs.sort(key=lambda r: (round(r.y0 / 6), r.x0))
    merged = []
    for r in rs:
        placed = False
        for i, m in enumerate(merged):
            same_line = abs(m.y0 - r.y0) < max(m.height, r.height) * 0.7
            close = r.x0 <= m.x1 + 14 and m.x0 <= r.x1 + 14
            if same_line and close:
                merged[i] = m | r
                placed = True
                break
        if not placed:
            merged.append(r)
    merged.sort(key=lambda r: (r.y0, r.x0))
    for a in range(1, len(merged)):   # لا إطارات متداخلة أبداً مهما كان مصدرها
        if merged[a].y0 < merged[a - 1].y1 and merged[a].x0 < merged[a - 1].x1 and merged[a - 1].x0 < merged[a].x1:
            mid = (merged[a].y0 + merged[a - 1].y1) / 2
            merged[a - 1] = fitz.Rect(merged[a - 1].x0, merged[a - 1].y0, merged[a - 1].x1, mid)
            merged[a] = fitz.Rect(merged[a].x0, mid, merged[a].x1, merged[a].y1)
    return [r for r in merged if r.width > 2 and r.height > 2][:6]

def render_page(doc, page_num, rects):
    page = doc[page_num]
    for r in _merge_rects(rects, page.rect):
        r = r + (-1.5, -1, 1.5, 1)
        # إطار أحمر رفيع فقط حول سطر جملة الإجابة، دون أي تعبئة تخفي النص.
        # التظليل الأصفر الموجود أصلاً في الكتاب لا يُمسّ.
        page.draw_rect(r, color=(1, 0, 0), fill=None, width=1.4, overlay=True)
    jpg = render_jpeg(page, DISPLAY_DPI, max_side=1800, quality=80)[0]
    return "data:image/jpeg;base64," + base64.b64encode(jpg).decode()


NO_MATCH = "لم أجد في الكتاب كلمات قريبة من سؤالك. جرّب صياغة أخرى بكلمات تظهر في الدرس نفسه."


_AR_LETTER = re.compile(r"[\u0621-\u064A\uFB50-\uFDFF\uFE70-\uFEFF]")  # يشمل حروف العرض بطبقات نص الكتب


def text_is_broken(text):
    """بعض كتب الوزارة تحمل طبقة نص مقطّعة ("ا لقانو ن")؛ نكتشفها ونستعمل الصورة بدلاً منها."""
    toks = (text or "").split()
    if len(toks) < 15:
        return False
    single = sum(1 for w in toks if len(w) == 1 and _AR_LETTER.match(w))
    return single / len(toks) > 0.12


def llm_page_text(page, toks, limit=2400):
    lines = [l.strip() for l in page.get_text("text").split("\n") if l.strip()]
    full = "\n".join(lines)
    if len(full) <= limit:
        return full
    comp = [norm(l).replace(" ", "") for l in lines]
    sc = [sum(1 for t in toks if t in c) for c in comp]
    center = max(range(len(lines)), key=lambda i: sc[i]) if any(sc) else 0
    lo = hi = center
    size = len(lines[center])
    while True:
        grew = False
        if lo > 0 and size + len(lines[lo - 1]) <= limit:
            lo -= 1
            size += len(lines[lo])
            grew = True
        if hi < len(lines) - 1 and size + len(lines[hi + 1]) <= limit:
            hi += 1
            size += len(lines[hi])
            grew = True
        if not grew:
            break
    keep = lines[lo:hi + 1]
    if hi < len(lines) - 2:
        keep = keep + lines[-2:]       # آخر سطرين غالباً فيهما رقم الصفحة المطبوع
    return "\n".join(keep)


def _line_groups(page):
    lines = OrderedDict()
    for w in page_words(page):
        lines.setdefault((w[5], w[6]), []).append(w)
    return list(lines.values())


def local_snippet(page, toks, span=2):
    """أفضل سطرين متتاليين فيهما كلمات السؤال: يرجع (النص، مستطيلات التظليل)."""
    groups = _line_groups(page)
    if not groups or not toks:
        return "", []
    texts = [norm(" ".join(w[4] for w in g)).replace(" ", "") for g in groups]
    sc = [sum(1 for t in toks if t in tx) for tx in texts]
    best, bi = 0.0, -1
    for i in range(len(groups)):
        v = sum(sc[i:i + span]) + (0.5 if sc[i] else 0)
        if v > best:
            best, bi = v, i
    if bi < 0:
        return "", []
    sel = groups[bi:bi + span]
    hit = [w for g in sel for w in g
           if any(t in norm(w[4]).replace(" ", "") or norm(w[4]).replace(" ", "") in t
                  for t in toks if len(t) >= 3)]
    rects = _tight_rects(page, hit) if hit else []
    if hit and not rects:
        # احتياط أخير: إطار حول الكلمات المطابقة نفسها بكل سطر، حتى لا تخرج صفحة بلا تحديد
        _by = {}
        for w in hit:
            _by.setdefault((w[5], w[6]), []).append(w)
        rects = [fitz.Rect(min(w[0] for w in g), min(w[1] for w in g),
                           max(w[2] for w in g), max(w[3] for w in g)) for g in _by.values()][:3]
    text = "\n".join(unicodedata.normalize("NFKC", " ".join(w[4] for w in g)) for g in sel)
    return text, rects


def local_fallback(doc, pi, toks):
    # الاحتياط المحلي: أفضل جملة من الكتاب نفسه، برقم الصفحة المطبوع لا رقم PDF،
    # وبإملاء مصحح وتحديد حول الجملة نفسها
    _dpi, derived, drects = _derive_best_highlight(doc, list(range(len(doc))), " ".join(toks))
    if derived and drects:
        pi, text, rects = _dpi, derived, drects
    else:
        text, rects = local_snippet(doc[pi], toks)
        # امسح كل الصفحات واختر الأعلى مطابقة لموضوع السؤال، لا أول صفحة فيها إطار
        _best = (sum(1 for t in set(toks) if len(t) >= 3 and t in norm(text)), pi, text, rects)
        for _pi in range(len(doc)):
            _t, _r = local_snippet(doc[_pi], toks)
            if _r:
                _sc = sum(1 for t in set(toks) if len(t) >= 3 and t in norm(_t))
                if _sc > _best[0]:
                    _best = (_sc, _pi, _t, _r)
        if _best[0] > 0:
            _sc, pi, text, rects = _best
    if text_is_broken(doc[pi].get_text("text")):
        text = ""
    text = fix_answer_spelling(text)
    printed = printed_page_of(doc[pi]) or (pi + 1)
    answer = (text + f"\nصفحة رقم {printed}") if text else "هذه أقرب صفحة لسؤالك، وقد ظُلّل الجزء المحتمل فيها."
    return {"page_number": printed, "pdf_page": pi + 1,
            "answer": answer,
            "highlight": text, "page_image": render_page(doc, pi, rects),
            "note": "الذكاء الاصطناعي لا يستجيب الآن، وهذه أقرب فقرة في الكتاب لسؤالك.",
            "detail": " | ".join(LAST_AI_ERRORS[-2:]) or None, "_cache": False}


_WEB_POOL = ThreadPoolExecutor(max_workers=4)
_WEB_CACHE = OrderedDict()
AI_STATUS = {"selftest": [], "at": None}
WEB_PROMPT = ("أنت باحث تعليمي. قد يكتب الطالب بلهجة عامية أو بصياغة مختصرة أو بأخطاء إملائية؛ "
              "افهم مقصوده أولاً وحوّله داخلياً إلى مصطلحات المنهج الفصحى، ثم ابحث في الإنترنت (في مصادر موثوقة) "
              "عن الإجابة الدقيقة لسؤاله في المنهج السعودي، وأجب بهذا الشكل بالضبط:\n"
              "ANSWER: الإجابة الدقيقة بالعربية في جملتين إلى أربع جمل\n"
              "TERMS: من 10 إلى 14 مصطلحاً وعبارة كما قد تظهر في نص الكتاب المدرسي، مفصولة بفواصل، تشمل: "
              "المصطلح الفصيح الرسمي، ومرادفاته، وصيغتي المفرد والجمع، واسم القانون أو التعريف كما يرد في الكتاب، "
              "وصيغة القانون بالرموز إن وُجدت، وكلمات مفتاحية من الشرح نفسه؛ ولا تكرر كلمات الطالب العامية كما هي\n"
              "سؤال الطالب: ")


def _think_cfg(model, level="low"):
    # low للأسئلة العادية (سرعة)، medium للمسائل/المقارنات/الجداول (ذكاء)؛ GEMINI_THINKING إن ضُبط يغلب
    if model.startswith("gemini-2"):
        return types.ThinkingConfig(thinking_budget=0)
    return types.ThinkingConfig(thinking_level=os.environ.get("GEMINI_THINKING") or level)


def _web_gemini(query):
    m = GEMINI_MODELS[0]
    r = gemini_client.models.generate_content(
        model=m, contents=WEB_PROMPT + query,
        config=types.GenerateContentConfig(tools=[types.Tool(google_search=types.GoogleSearch())],
                                           thinking_config=_think_cfg(m), max_output_tokens=2000))
    return (r.text or "").strip()


def _web_claude(query):
    r = client.messages.create(model=CLAUDE_MODEL, max_tokens=800,
                               tools=[{"type": "web_search_20250305", "name": "web_search", "max_uses": 2}],
                               messages=[{"role": "user", "content": WEB_PROMPT + query}])
    return "".join(b.text for b in r.content if getattr(b, "type", "") == "text").strip()


def web_reference(query):
    """يبحث في الإنترنت عن الإجابة الصحيحة ويرجع (الإجابة، مصطلحات تُستعمل للبحث داخل الكتاب)."""
    if not WEB_SEARCH:
        return "", []
    ck = " ".join(query_tokens(query)) or norm(query)
    if ck in _WEB_CACHE:
        return _WEB_CACHE[ck]
    fns = []
    if gemini_client and GEMINI_MODELS:
        fns.append(_web_gemini)
    if client:
        fns.append(_web_claude)
    for fn in fns:
        try:
            raw = fn(query)
            a = re.search(r"ANSWER\s*:\s*(.+?)(?=\n\s*TERMS\s*:|$)", raw, re.S)
            t = re.search(r"TERMS\s*:\s*(.+)$", raw, re.S)
            ans = (a.group(1).strip() if a else raw.strip())[:900]
            terms = [x.strip() for x in re.split(r"[،,\n]", t.group(1))] if t else []
            terms = [x for x in terms if x][:16]
            if ans:
                _WEB_CACHE[ck] = (ans, terms)
                while len(_WEB_CACHE) > 80:
                    _WEB_CACHE.popitem(last=False)
                return ans, terms
        except Exception as e:
            print(f"[WEB] {fn.__name__}: {type(e).__name__}: {str(e)[:200]}")
            _note_ai_error("web", fn.__name__, e)
    return "", []


def run_ai_selftest():
    """يجرّب كل موديل (وبحث الإنترنت) بطلب صغير ويخزّن النتيجة؛ تظهر في /api/ai-status وفي سجل Render."""
    pages = [{"label": "[اختبار]", "text": "اكتب كلمة واحدة فقط: تم"}]
    jobs = []
    if client:
        jobs += [("claude", m) for m in [CLAUDE_MODEL] + CLAUDE_FALLBACKS]
    if gemini_client:
        jobs += [("gemini", m) for m in GEMINI_MODELS]
    if WEB_SEARCH and gemini_client and GEMINI_MODELS:
        jobs.append(("web-gemini", GEMINI_MODELS[0]))
    if WEB_SEARCH and client:
        jobs.append(("web-claude", CLAUDE_MODEL))

    def one(job):
        provider, model = job
        t0 = time.time()
        try:
            if provider == "claude":
                out = call_claude(pages, "أجب بكلمة واحدة.", 30, model)
            elif provider == "gemini":
                out = call_gemini(model, pages, "أجب بكلمة واحدة.", 30)
            elif provider == "web-gemini":
                out = _web_gemini("ما عاصمة المملكة العربية السعودية؟")
            else:
                out = _web_claude("ما عاصمة المملكة العربية السعودية؟")
            return {"provider": provider, "model": model, "ok": bool(out), "ms": int((time.time() - t0) * 1000),
                    "error": "" if out else "رد فارغ"}
        except Exception as e:
            return {"provider": provider, "model": model, "ok": False, "ms": int((time.time() - t0) * 1000),
                    "error": f"{type(e).__name__}: {str(e)[:220]}"}
    if not jobs:
        AI_STATUS["selftest"], AI_STATUS["at"] = [], time.strftime("%Y-%m-%d %H:%M:%S")
        return []
    with ThreadPoolExecutor(max_workers=len(jobs)) as ex:
        res = list(ex.map(one, jobs))
    AI_STATUS["selftest"], AI_STATUS["at"] = res, time.strftime("%Y-%m-%d %H:%M:%S")
    for r in res:
        print("[AI-SELFTEST]", r)
    return res


def rrf(lists, k=3):
    sc = {}
    for lst in lists:
        for r, p in enumerate(lst):
            sc[p] = sc.get(p, 0) + 1.0 / (k + r)
    return [p for p, _ in sorted(sc.items(), key=lambda x: -x[1])]


def expand_query(query):
    """إذا لم تُوجد كلمات السؤال في الكتاب (لهجة عامية أو مرادفات) نطلب من الموديل كلمات فصيحة مرادفة."""
    try:
        pages = [{"label": "[سؤال طالب]", "text": query}]
        raw, _ = run_models(
            pages, lambda p: ("هذا سؤال طالب عن كتاب مدرسي سعودي، وقد يكون بلهجة عامية أو مختصراً أو فيه أخطاء إملائية. "
                              "افهم مقصوده واكتب من 8 إلى 12 كلمة مفتاحية فصيحة ومصطلحات علمية ومرادفات قد ترد في نص الدرس، "
                              "تشمل المفرد والجمع واسم القانون أو التعريف الرسمي، مفصولة بمسافات فقط وبدون أي شرح."),
            max_tokens=80, hedge=3.0)
        return raw.strip()[:200]
    except Exception:
        return ""


def printed_page_of(page):
    """الرقم المطبوع من الصفحة نفسها (أسفلها غالباً) لا من تخمين الموديل: كلمة رقمية
    وحيدة قرب أسفل الصفحة أو أعلاها. يرجع None إن لم يثبت."""
    try:
        words = page_words(page)
        H = page.rect.height or 1
        cands = []
        for w in words:
            t = unicodedata.normalize("NFKC", w[4]).strip()
            t = t.translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
            if t.isdigit() and 1 <= int(t) <= 999:
                y = (w[1] + w[3]) / 2 / H
                if y > 0.88 or y < 0.07:
                    cands.append((abs(y - 0.95) if y > 0.5 else abs(y - 0.04), int(t)))
        if cands:
            cands.sort()
            return cands[0][1]
        # احتياط عام: رقم وحيد في سطره البصري كاملاً (رقم صفحة مطبوع بلا نص مجاور)
        lines = {}
        for w in words:
            lines.setdefault(round(((w[1] + w[3]) / 2) / 6), []).append(w)
        solo = []
        for ws in lines.values():
            if len(ws) == 1:
                t = unicodedata.normalize("NFKC", ws[0][4]).strip().translate(str.maketrans("٠١٢٣٤٥٦٧٨٩", "0123456789"))
                if t.isdigit() and 1 <= int(t) <= 999:
                    solo.append((((ws[0][1] + ws[0][3]) / 2 / H), int(t)))
        if solo:
            solo.sort(reverse=True)  # الأقرب لأسفل الصفحة
            return solo[0][1]
    except Exception:
        pass
    return None


def answer_question(path, key, query, history=""):
    idx = get_index(path, key)
    n_pages = len(idx.norm)
    small = n_pages <= SMALL_DOC        # ملف صغير (حتى صفحة واحدة): الموديل يقرأ كل صفحاته مباشرة
    hist = clean_history(history)
    if needs_context(query) and not hist:
        # إشارة بلا سياق وبلا موضوع: توضيح واحد بخيارين فوراً، دون بحث أو انتظار أو تخمين صفحة
        return {"page_number": None, "pdf_page": None, "highlight": "", "page_image": None, "note": None,
                "answer": "تقصد أي وحدة؟ أ) شرح آخر درس سألت عنه، أو ب) اكتب اسم الدرس أو القانون وأجيبه لك من الكتاب على طول.",
                "verified": False, "_cache": False}
    followup = bool(hist) and (len(norm(query).split()) <= 4 or is_followup_ref(query))
    search_query = (hist[-300:] + " " + query) if followup else query
    search_query = correct_query(canonical_query(search_query))   # ماهو=تعريف + تصحيح إملائي قبل البحث
    search_query = fuzzy_correct_with_book(search_query, idx)     # + تصحيح من مفردات الكتاب نفسه (أي مادة)
    if not small:
        ensure_ocr(path, key, idx, wait=0)   # OCR بالخلفية فقط: لا انتظار تجهيز عند كل سؤال
    pct = 100 if small else idx.pct()
    note = None if pct >= 100 else f"جاري تجهيز الكتاب (تمت قراءة {pct}% من صفحاته). أعد السؤال بعد قليل لنتيجة أدق."
    ref, terms = "", []
    local_terms = local_search_terms(search_query)   # مرادفات فصحى محلية لعامية الطالب وأخطائه
    topic = detect_topic(search_query)
    if topic:
        local_terms = (local_terms + " " + topic).strip()   # تضييق الصفحات على المادة/الدرس المكتشف محلياً
    # بحث محلي أولاً: إذا وُجدت صفحة قوية محلياً لا ننتظر بحث الويب إطلاقاً (أسرع طريق موثوق)
    comp = idx.compact()
    _pre_cands, _pre_best = ([], 0.0) if small else rank_pages(idx.norm, search_query + " " + local_terms, top_n=CAND_PAGES, comp=comp)
    strong_local = bool(_pre_cands) and _pre_best >= 3.0
    # بحث الويب لا يبدأ أصلاً إذا وُجدت صفحة محلية قوية (لا انتظار ولا استهلاك)
    fut = _WEB_POOL.submit(web_reference, search_query) if (WEB_SEARCH and not small and not strong_local) else None
    if fut is not None:
        try:
            ref, terms = fut.result(timeout=WEB_TIMEOUT)
        except Exception:
            ref, terms = "", []
    toks = query_tokens(search_query + " " + local_terms + " " + " ".join(terms))
    if small:
        cands = list(range(n_pages))
    else:
        cands, best = rank_pages(idx.norm, search_query, top_n=CAND_PAGES, comp=comp)
        ranked = [cands] if cands else []
        if local_terms:
            lc, lb = rank_pages(idx.norm, local_terms, top_n=CAND_PAGES, comp=comp)
            if lc:
                ranked.append(lc)
            best = max(best, lb)
        if terms:
            tc, tb = rank_pages(idx.norm, " ".join(terms), top_n=CAND_PAGES, comp=comp)
            if tc:
                ranked.append(tc)
            best = max(best, tb)
        if len(ranked) > 1:
            cands = rrf(ranked)[:CAND_PAGES]
        elif ranked:
            cands = ranked[0]
        if not cands:
            extra = expand_query(query)
            if extra:
                cands, best = rank_pages(idx.norm, query + " " + extra, top_n=CAND_PAGES, comp=comp)
                toks = query_tokens(query + " " + extra)
        if not cands or best <= 0:
            if ref:
                return {"page_number": None, "pdf_page": None, "highlight": "", "page_image": None, "note": note,
                        "answer": ref + "\n\n(هذه الإجابة من بحث الإنترنت، ولم أجد هذا الموضوع في الكتاب.)",
                        "verified": True, "_cache": False}
            return {"page_number": None, "pdf_page": None, "answer": NO_MATCH, "highlight": "",
                    "page_image": None, "note": note, "_cache": False}
        wide = list(cands)
        for base in list(cands[:2]):
            for nb in (base - 1, base + 1):
                if 0 <= nb < n_pages and nb not in wide:
                    wide.append(nb)
        cands = wide[:CAND_PAGES + 1]

    doc = fitz.open(path)
    try:
        def attempt(cand_list, extra_note=""):
            pages, dims, used, imgs = [], {}, [], 0
            limit = 3500 if small else 1400
            for i in cand_list:
                raw_text = doc[i].get_text("text")
                as_text = (i not in idx.ocr_done) and len(raw_text.strip()) >= 120 and not text_is_broken(raw_text)
                if as_text:
                    pages.append({"label": f"[صفحة رقم {i + 1}]", "text": llm_page_text(doc[i], toks, limit)})
                    used.append(i)
                elif imgs < (SMALL_DOC if small else MAX_IMG_PAGES):
                    jpg, pw, ph, z = render_jpeg(doc[i], ANALYSIS_DPI)
                    dims[i] = (pw, ph, z)
                    pages.append({"label": f"صفحة رقم {i + 1} (أبعاد الصورة: {pw}x{ph} بكسل):", "jpeg": jpg})
                    used.append(i)
                    imgs += 1
            base_make = (lambda p: image_instructions(query, p, ref, hist)) if dims else (lambda p: text_instructions(query, ref, hist))
            make = (lambda p: base_make(p) + extra_note) if extra_note else base_make
            # أقوى موديل متاح فعلياً لكل سؤال (pro إن وُجد) مع تفكير متوسط
            _hard = classify_request(query) in ("مقارنة", "مسألة", "جدول") or bool(re.search(r"(احسب|اوجد|جدول|قارن|الفرق)", norm(query)))
            raw, provider = run_models(pages, make, max_tokens=600 if dims else 550, hard=_hard)
            return raw, provider, used, dims

        try:
            raw, provider, used, dims = attempt(cands)
        except AIUnavailable:
            try:
                time.sleep(0.6)
                raw, provider, used, dims = attempt(cands)
            except AIUnavailable:
                pi = cands[0] if cands else 0
                if doc[pi].get_text("text").strip():
                    return local_fallback(doc, pi, toks)
                raise
        answer, page_idx, printed, boxes, highlight = parse_reply(raw, used)
        # تحقق جودة صارم: أي خلل (غير موجود/خلط مصطلحين/ثابت بلا قيمة/قانون بلا نص/اقتباس مبتور) = إعادة محاولة بتصحيح صريح
        def _issues(ans, pi, hl):
            """بوابة جودة عامة لأي مادة: اكتمال بحسب نية الطالب، لا فحوص خاصة بدرس."""
            qn, an = norm(search_query + " " + query), norm(ans)
            it = parse_intent(query + " " + search_query)
            iss = []
            if pi is None and ("غير موجود" in ans or "من خارج الكتاب" in ans):
                iss.append("قلت غير موجود؛ ابحث بكل مرادفات المصطلح وصيغه في كل الصفحات المرفقة، فالمعنى موجود غالباً بصياغة الكتاب، وأجب منه مع الصفحة والتحديد")
            _arabic_words = re.findall(r"[\u0621-\u064A]{2,}", re.sub(r"\$\$.*?\$\$", "", ans, flags=re.S))
            if pi is not None and len(_arabic_words) < 8:
                iss.append("الإجابة ناقصة/قصيرة جداً؛ أكملها من الكتاب بجملة مباشرة وشرح قصير")
            _num_words = ("واحد", "اثنان", "ثلاثة", "اربعة", "أربعة", "خمسة", "ستة", "سته", "سبعة", "ثمانية", "تسعة", "عشرة", "مئة", "الف", "ألف")
            if pi is not None and it["wants_value"] and not (re.search(r"\d", ans) or any(w in an for w in _num_words)):
                iss.append("الطالب يطلب قيمة/مقداراً وإجابتك بلا قيمة؛ اذكر القيمة كما في الكتاب (رقماً أو كلمات) مع رمزها إن وُجد")
            if pi is not None and it["wants_unit"] and not ("وحده" in an or "وحدة" in ans or "لا توجد وحده" in an
                                                            or re.search(r"(N|J|W|kg|m/s|Pa|Hz|mol|V|A|Ω)", ans)):
                iss.append("وحدة القياس ناقصة؛ اذكر وحدة القياس كما في الكتاب، أو اكتب: وحدة القياس: لا توجد وحدة إن لم توجد")
            if pi is not None and it["is_law"]:
                if len(_arabic_words) < 12 or not any(k in an for k in ("ينص", "تنص", "على ان", "يساوي", "يتناسب", "علاقه")):
                    iss.append("القانون ناقص؛ اكتب نص القانون بالكلمات أولاً كما في الكتاب ثم القانون بالرموز ثم وحدة القياس ثم صفحة رقم")
                _page_text = doc[pi].get_text("text") if pi is not None else ""
                if "=" in _page_text and "$$" not in ans and "$" not in ans:
                    iss.append("القانون بالرموز ناقص؛ اكتبه بصيغة LaTeX بين $$...$$ بنفس شكل الكتاب")
            if pi is not None and it["is_compare"]:
                _sides = [t for t in query_tokens(search_query) if len(t) >= 3]
                _missing = [t for t in _sides if t not in an]
                if len(_missing) >= max(1, len(_sides) // 2):
                    iss.append("المقارنة ناقصة؛ اذكر تعريف كل طرف ووجوه الفرق بينهما من الكتاب")
            if pi is not None and it["yes_no"] and not any(k in an for k in ("لا يتغير", "ثابت", "محفوظ", "يبقى", "يتغير", "نعم", "لا يضيع")):
                iss.append("سؤال نعم/لا؛ ابدأ بحكم صريح عن الثبات/التغير ثم الشرط والنص من الكتاب")
            if pi is not None and re.search(r"(إذا|لو)", query) and re.search(r"(تضاعف|زاد|نقص|قل|تغير|يحدث)", query):
                _plain = re.sub(r"\$\$.*?\$\$", "", ans, flags=re.S)
                if not re.search(r"\d|ضعف|نصف|ربع|ثمان|جذر|√|مرات|مربع|مكعب النسبة", _plain) or \
                   (re.search(r"تضاعف", query) and not re.search(r"\d|جذر|√|ضعف|نصف|ربع|ثمان|مرات", _plain)):
                    iss.append("سؤال استنتاجي عن تغير مقدار؛ احسب نسبة التغير عددياً من القانون (كم ضعفاً/كم مرة) واذكرها صراحة، لا تكتفِ بقول أكبر/أصغر")
            if re.search(r"وحدة القياس:\s*[^\n]*(مذكورة|صريحة|قياس\s+\S+\s+قياس)", ans) or \
               ("لا توجد وحدة" in ans and re.search(r"(وحدت\S*|وحدة قياس\S*)\s+(هي\s+)?\(?[\u0621-\u064A]{3,}", ans)):
                iss.append("سطر وحدة القياس متناقض أو مشوه؛ اكتب الوحدة الصريحة وحدها أو: وحدة القياس: لا توجد وحدة، لا تجمعهما")
            if re.search(r"[\u0590-\u05FF\u0400-\u04FF\u4E00-\u9FFF]", ans):
                iss.append("في الإجابة حروف غريبة مشوهة داخل كلمة؛ اكتب الكلمة العربية/الإنجليزية الصحيحة وحدها دون أي حروف من لغة أخرى")
            if any(k in ans for k in ("محفوط", "التفاعالت", "يثمثل", "زخواص", "للأعتدة", "الاعتدة")):
                iss.append("في الإجابة كلمة مشوهة إملائياً؛ راجع الإملاء واكتب الكلمات بصورتها الصحيحة")
            _vocab = set()
            for _pi in used:
                _vocab.update(norm(doc[_pi].get_text("text")).split())
            if pi is not None and _highlight_bad(hl, _vocab, query_tokens(search_query)):
                iss.append("EXACT_TEXT مبتور أو مشوه أو جزء من جملة مجاورة؛ انسخ جملة الإجابة كاملة وحدها من أولها لآخرها حرفياً من الكتاب")
            # مطابقة الموضوع عموماً: إجابة عن موضوع آخر (صفحة مجاورة) تُرفض وتُعاد
            _dt = [t for t in set(query_tokens(search_query)) if len(t) >= 3 and t not in _COMMON]
            _dt += [w.lower() for w in re.findall(r"[A-Za-z]{3,}", query)]
            _hay = an + " " + norm(hl) + " " + ans.lower()
            if pi is not None and len(_dt) >= 3:
                _present = sum(1 for t in _dt if t in _hay)
                if _present * 3 < len(_dt):
                    iss.append("الإجابة عن موضوع آخر غير سؤال الطالب؛ أجب عن المصطلح/الموضوع المطلوب نفسه من صفحته في الكتاب")
            for _a, _b in (("past", "present"), ("present", "past"), ("الماضي", "المضارع"), ("المضارع", "الماضي")):
                if _a in query.lower() and _b not in query.lower() and _a not in ans.lower() and _b in ans.lower():
                    iss.append("خلطت بين مصطلحين متقابلين؛ أجب عن المطلوب في السؤال تحديداً لا عن مقابله")
            if pi is not None and re.search(r"(اذكر|عدد|عدّد|ما هي|وش هي)", query) and ans.count("،") + ans.count(",") < 2:
                iss.append("الطالب يطلب تعداداً؛ اذكر العناصر كلها كما في الكتاب مفصولة بفواصل، لا تعريفاً عاماً فقط")
            return iss
        _iss = _issues(answer, page_idx, highlight)
        for _retry_round in range(1):
         if _iss:
             wide_q = search_query + " " + local_terms + " " + " ".join(terms)
             wc, _wb = rank_pages(idx.norm, wide_q, top_n=10, comp=comp)
             expanded = list(OrderedDict.fromkeys(wc + cands))
             for base in list(expanded[:3]):
                 for nb in (base - 1, base + 1):
                     if 0 <= nb < n_pages and nb not in expanded:
                         expanded.append(nb)
             expanded = expanded[:5] if not small else list(range(n_pages))
             if expanded:
                 try:
                     raw2, provider2, used2, dims2 = attempt(expanded,
                         "\nإعادة محاولة بعد فحص جودة فاشل، أصلح كل ما يلي ولا تكرر الخطأ: " + "؛ ".join(_iss) + ". "
                         "ابحث في كل الصفحات المرفقة وبكل مرادفات المصطلح وصيغه "
                         "(ماهو/تعريف/ايش هو/وش يعني/المصطلح وحده طلب واحد، والسؤال الوصفي بلا اسم يعني استنتاج المصطلح من الوصف). "
                         "إذا وُجد المعنى بأي صياغة فأجب من الكتاب مع الصفحة وEXACT_TEXT عربي حرفي كامل، "
                         "ولا تقل غير موجود إلا إذا غاب المعنى نفسه عن كل الصفحات فعلاً.\n")
                     a2, pi2, pr2, b2, h2 = parse_reply(raw2, used2)
                     if pi2 is not None and len(_issues(a2, pi2, h2)) < len(_iss):
                         answer, page_idx, printed, boxes, highlight = a2, pi2, pr2, b2, h2
                         provider, used, dims = provider2, used2, dims2
                 except AIUnavailable:
                     pass
         _iss = _issues(answer, page_idx, highlight)
        # إصلاح حتمي أخير عموميًا: خلط مصطلحين متقابلين مع تحديد صحيح = الإجابة من جملة التحديد نفسها
        for _a, _b in (("past", "present"), ("present", "past")):
            if _a in query.lower() and _b not in query.lower() and _a not in answer.lower() and _b in answer.lower() and highlight and _a in highlight.lower():
                _hl = highlight.strip().rstrip(".")
                _pline = re.search(r"(?m)^صفحة رقم\s*:?\s*\d+\.?\s*$", answer)
                answer = _hl[:1].upper() + _hl[1:] + "."
                if _pline:
                    answer += "\n" + _pline.group(0).strip()
                break
        # كلمة فيها حروف غريبة: استبدلها بأقرب كلمة من مفردات صفحات الكتاب المستخدمة
        if re.search(r"[\u0590-\u05FF\u0400-\u04FF\u4E00-\u9FFF]", answer):
            import difflib as _dl
            _vocab_map = {}
            for _pi in used:
                for _w in re.findall(r"[\u0621-\u064A]{3,}", doc[_pi].get_text("text")):
                    _vocab_map.setdefault(norm(_w), _w)
            def _fix_garbled(m):
                _tok = m.group(0)
                _clean = re.sub(r"[^\u0621-\u064A]", "", _tok)
                _close = _dl.get_close_matches(norm(_clean), list(_vocab_map), n=1, cutoff=0.55)
                return _vocab_map[_close[0]] if _close else _clean
            answer = re.sub(r"[^\s]*[\u0590-\u05FF\u0400-\u04FF\u4E00-\u9FFF][^\s]*", _fix_garbled, answer)
        answer = answer.replace("للأعتدة", "للعادات").replace("الاعتدة", "العادات")
        # حساب حتمي عام لقانون قوى: إذا تضاعف مقدار الطرف الأيمن ولم تذكر الإجابة
        # نسبة التغير عددياً، احسبها من أسّي القانون نفسه (2^(b/a)) وأضفها صراحة
        if page_idx is not None and "تضاعف" in query:
            _plain2 = re.sub(r"\$\$.*?\$\$", "", answer, flags=re.S)
            _fm = re.search(r"\^\s*\{?(\d+)\}?\s*=.*?\^\s*\{?(\d+)\}?", answer, flags=re.S)
            if _fm and not re.search(r"sqrt|جذر|√", answer):
                _a, _b = int(_fm.group(1)), int(_fm.group(2))
                if _a and _b:
                    _factor = 2 ** (_b / _a)
                    _whole = int(round(_factor)) if abs(_factor - round(_factor)) < 1e-9 else None
                    _fs = str(_whole) if _whole else (r"2\sqrt{2}" if (_a, _b) == (2, 3) else f"{_factor:.3g}")
                    answer = answer.rstrip() + f"\nوبالحساب من القانون: عند تضاعف المقدار يزداد المقدار المقابل بمعامل $$" + _fs + "$$."
        # استنتاج حتمي عام للتناسب: تضاعف/تنصيف أحد الطرفين في علاقة عكسية أو طردية
        if page_idx is not None and re.search(r"(إذا|لو)", query) and "نصف" not in answer and "ضعف" not in answer:
            _inv = "عكسي" in norm(answer)
            _dir = "طردي" in norm(answer)
            if re.search(r"(تضاعف|زاد[^.]*الضعف|إلى الضعف|الى الضعف)", query):
                if _inv:
                    answer = answer.rstrip() + "\nإذن عند تضاعف أحد المقدارين يقل المقدار الآخر إلى النصف."
                elif _dir:
                    answer = answer.rstrip() + "\nإذن عند تضاعف أحد المقدارين يتضاعف المقدار الآخر أيضًا."
            elif re.search(r"(نقص[^.]*النصف|إلى النصف|الى النصف|قل[^.]*النصف)", query):
                if _inv:
                    answer = answer.rstrip() + "\nإذن عند نقص أحد المقدارين إلى النصف يزداد المقدار الآخر إلى الضعف."
                elif _dir:
                    answer = answer.rstrip() + "\nإذن عند نقص أحد المقدارين إلى النصف يقل المقدار الآخر إلى النصف أيضًا."
        # حارس أخير: إجابة تعريف/قانون من صفحة تقويم = بدّل لصفحة شرح فيها جملة الإجابة
        if page_idx is not None and not small and _is_assessment_norm(idx.norm[page_idx]):
            _it0 = parse_intent(query + " " + search_query)
            if (_it0["is_law"] or _it0["is_def"]) and not any(k in norm(query) for k in ("تقويم", "تدريب", "حل السؤال")):
                _wc, _ = rank_pages(idx.norm, search_query + " " + local_terms, top_n=10, comp=comp)
                _expl = [i for i in _wc if not _is_assessment_norm(idx.norm[i])]
                if _expl:
                    _dpi0, _der0, _drr0 = _derive_best_highlight(doc, _expl, search_query + " " + local_terms)
                    if _drr0 and _der0:
                        page_idx, highlight, printed = _dpi0, _der0, None
                        if _dpi0 not in used:
                            used = used + [_dpi0]
        rects = []
        _page_vocab = set()
        for _pi in used:
            _page_vocab.update(norm(doc[_pi].get_text("text")).split())
        _subj = query_tokens(search_query + " " + local_terms)
        # نص التحديد: الاقتباس العربي، وإن غاب/كان معادلة فأول جملة عربية من الإجابة
        locate_text = highlight
        if not locate_text and page_idx is not None:
            for sent in re.split(r"[.\n]", answer):
                if len(re.findall(r"[\u0621-\u064A]{3,}", sent)) >= 4 and "صفحة" not in sent:
                    locate_text = sent.strip()
                    break
        if locate_text and page_idx is not None:
            found = {}
            for pi in used:
                rr = locate_rects(doc[pi], locate_text, search_query)
                if rr:
                    found[pi] = rr
            if found and page_idx not in found:
                _qt = [t for t in query_tokens(search_query) if len(t) >= 3 and t not in _COMMON]
                _hn = norm(locate_text)
                if not _qt or any(t in _hn for t in _qt):  # لا تبدّل لصفحة اقتباس لا يمت للسؤال
                    page_idx = next(iter(found))
                    printed = None
            rects = found.get(page_idx, [])
            if not rects and page_idx is not None:
                _ht = [t for t in query_tokens(locate_text) if t not in _COMMON]
                _t, _rr = local_snippet(doc[page_idx], _ht, span=2)
                if len(_ht) >= 3 and sum(1 for t in _ht if t in norm(_t).replace(" ", "")) >= max(3, int(len(_ht) * 0.6 + 0.999)):
                    rects = _rr
        # اقتباس الموديل مبتور/مشوه أو بلا تحديد: اشتق جملة التحديد من صفحات الكتاب نفسها (أي مادة)
        if page_idx is not None and (not rects or _highlight_bad(highlight, _page_vocab, _subj)):
            _dpi, _derived, _drr = _derive_best_highlight(doc, used, search_query + " " + local_terms)
            if _drr:
                page_idx, rects, highlight, locate_text = _dpi, _drr, _derived, _derived
                printed = None
        if not rects and page_idx is not None:
            _ht2 = [t for t in query_tokens(search_query + " " + answer) if t not in _COMMON]
            _t2, _rr2 = local_snippet(doc[page_idx], _ht2, span=2)
            if _rr2 and _t2:
                rects, highlight = _rr2, fix_answer_spelling(_t2)
        if not rects and page_idx is not None:
            _t3, _rr3 = local_snippet(doc[page_idx], [t for t in query_tokens(search_query) if t not in _COMMON], span=2)
            if _rr3:
                rects, highlight = _rr3, fix_answer_spelling(_t3)
        if not rects and page_idx is not None:
            _latin = [w.lower() for w in re.findall(r"[A-Za-z]{2,}", search_query + " " + answer)]
            if _latin:
                _t4, _rr4 = local_snippet(doc[page_idx], _latin, span=2)
                if _rr4:
                    rects, highlight = _rr4, fix_answer_spelling(_t4)
        if rects and not highlight:
            highlight = locate_text or ""
        if not rects and boxes and page_idx in dims:
            w, h, z = dims[page_idx]
            k = 1.0 / z
            raw_rects = []
            for b in to_pixel_boxes(boxes, provider, w, h):
                raw_rects.append(fitz.Rect(min(b[0], b[2]) * k, min(b[1], b[3]) * k, max(b[0], b[2]) * k, max(b[1], b[3]) * k))
            rects = _validated_box_rects(doc[page_idx], raw_rects, locate_text)
        if page_idx is None:
            return {"page_number": None, "pdf_page": None,
                    "answer": answer or "لم يتم العثور على إجابة واضحة.", "highlight": "",
                    "page_image": None, "note": note, "verified": bool(ref), "_cache": False}
        # رقم الصفحة من الصفحة المعروضة نفسها يغلب تخمين الموديل، وتصحيح ذكره داخل الإجابة
        real_printed = printed_page_of(doc[page_idx])
        if real_printed:
            # أي ذكر لرقم صفحة داخل الإجابة = الرقم المطبوع وحده، بلا أرقام PDF داخلية مكررة
            answer = re.sub(r"صفحة مطبوعة\s*:\s*\d+", f"صفحة رقم {real_printed}", answer)
            answer = re.sub(r"(صفحة رقم\s*:?\s*)\d+", r"\g<1>" + str(real_printed), answer)
            answer = re.sub(r"\(صفحة\s*\d+\)", f"(صفحة {real_printed})", answer)
            answer = re.sub(r"(صفحة رقم\s*:?\s*" + str(real_printed) + r")\s*\|\s*صفحة رقم\s*:?\s*" + str(real_printed), r"\1", answer)
            printed = real_printed
        # إكمال حتمي عام: وحدة قياس مذكورة صراحة في الصفحة وغائبة عن الإجابة، ورقم الصفحة
        _page_norm = norm(doc[page_idx].get_text("text"))
        if "وحدة القياس" not in answer and "لا توجد وحدة" not in answer:
            _um = re.search(r"وحدة القياس\s*[:：]?\s*([^\n.،]{2,40})", doc[page_idx].get_text("text"))
            if _um and parse_intent(query)["wants_unit"]:
                answer = answer.rstrip() + "\nوحدة القياس: " + _um.group(1).strip()
        _shown_page = printed if printed else page_idx + 1
        if _shown_page:
            # أي ذكر صفحة داخل الإجابة = صفحة الشارة نفسها دائماً، بلا رقم PDF داخلي
            # مكرر ولا قوس شارد، حتى لو لم يُرصد الرقم المطبوع من الصفحة نفسها
            answer = re.sub(r"\(\s*\n?\s*صفحة رقم\s*:?\s*\d+\s*\)", f"\nصفحة رقم {_shown_page}", answer)
            answer = re.sub(r"صفحة مطبوعة\s*:\s*\d+", f"صفحة رقم {_shown_page}", answer)
            answer = re.sub(r"(صفحة رقم\s*:?\s*)\d+", r"\g<1>" + str(_shown_page), answer)
            answer = re.sub(r"\(صفحة\s*\d+\)", f"(صفحة {_shown_page})", answer)
            answer = re.sub(r"(صفحة رقم " + str(_shown_page) + r"\.?\s*\n\s*)+", f"صفحة رقم {_shown_page}\n", answer)
            answer = answer.rstrip()
            if not re.search(r"صفحة رقم\s*:?\s*" + str(_shown_page) + r"\b", answer):
                answer = answer + f"\nصفحة رقم {_shown_page}"
        if re.search(r"example|مثال", query, re.I) and not re.search(r"example\s*:|مثال\s*[:：]", answer, re.I):
            _ex = re.search(r"(?:Example|مثال)\s*[:：]\s*[^\n.]+\.?", doc[page_idx].get_text("text"), re.I)
            if _ex:
                answer = answer.rstrip() + "\n" + _ex.group(0).strip()
        answer = fix_answer_spelling(answer)
        return {"page_number": printed if printed else page_idx + 1, "pdf_page": page_idx + 1,
                "answer": answer or "لم يتم العثور على إجابة واضحة.", "highlight": fix_answer_spelling(highlight),
                "page_image": render_page(doc, page_idx, rects), "note": note, "verified": bool(ref),
                "_cache": pct >= 100}
    finally:
        doc.close()

_ANS_TTL = 6 * 3600   # كاش إجابات بذاكرة: 6 ساعات كحد أقصى
def cached_answer(path, key, query, history=""):
    hist = clean_history(history)
    # سؤال متابعة قصير يعتمد على السياق: لا يُكاش كأنه سؤال مستقل
    use_cache = not (hist and (len(norm(query).split()) <= 4 or is_followup_ref(query)))
    ck = (key, " ".join(query_tokens(canonical_query(query))) or norm(canonical_query(query)))
    if use_cache:
        with _ANS_LOCK:
            hit = _ANS_CACHE.get(ck)
            if hit and time.time() - hit[0] < _ANS_TTL:
                _ANS_CACHE.move_to_end(ck)
                return dict(hit[1])
            if hit:
                del _ANS_CACHE[ck]
    result = answer_question(path, key, query, hist)
    cacheable = result.pop("_cache", False) and result.get("page_number") is not None
    if cacheable and use_cache:
        with _ANS_LOCK:
            _ANS_CACHE[ck] = (time.time(), dict(result))
            while len(_ANS_CACHE) > 120:
                _ANS_CACHE.popitem(last=False)
    return result


def respond(fn):
    try:
        return fn()
    except ApiError as e:
        return JSONResponse(status_code=e.status, content={"error": e.msg, "error_ar": e.msg, "retry": e.retry,
                                                           "detail": getattr(e, "detail", None)})
    except Exception as e:
        print(f"[ERROR] {type(e).__name__}: {e}")
        msg = "حدث خطأ غير متوقع أثناء المعالجة. حاول مرة أخرى."
        return JSONResponse(status_code=500, content={"error": msg, "error_ar": msg, "detail": str(e)[:200], "retry": True})


# ═════════════════════════ الملفات والرفع ═════════════════════════
def save_stream(up: UploadFile, dest_tmp: str, limit=MAX_UPLOAD):
    h, size = hashlib.sha1(), 0
    with open(dest_tmp, "wb") as out:
        while True:
            chunk = up.file.read(1024 * 1024)
            if not chunk:
                break
            size += len(chunk)
            if size > limit:
                out.close()
                os.remove(dest_tmp)
                raise ApiError("حجم الملف أكبر من 500 ميجابايت.", 413)
            h.update(chunk)
            out.write(chunk)
    return h.hexdigest(), size


_IMG_MAGIC = [(b"\x89PNG", "png"), (b"\xff\xd8", "jpg"), (b"GIF8", "gif"), (b"BM", "bmp"),
              (b"II*\x00", "tiff"), (b"MM\x00*", "tiff")]
_IMG_EXT = {"png", "jpg", "jpeg", "gif", "bmp", "tif", "tiff", "webp", "heic", "heif", "avif"}


def _fitz_convert(src, ext=None):
    d = fitz.open(src, filetype=ext) if ext else fitz.open(src)
    try:
        return d.convert_to_pdf()
    finally:
        d.close()


def _image_to_pdf_bytes(src, kind):
    try:   # Pillow (اختياري) يعالج اتجاه صور الجوال وصيغ webp/heic
        from PIL import Image, ImageOps
        try:
            from pillow_heif import register_heif_opener
            register_heif_opener()
        except Exception:
            pass
        im = ImageOps.exif_transpose(Image.open(src)).convert("RGB")
        im.thumbnail((4000, 4000))
        buf = io.BytesIO()
        im.save(buf, "JPEG", quality=90)
        d = fitz.open(stream=buf.getvalue(), filetype="jpeg")
        try:
            return d.convert_to_pdf()
        finally:
            d.close()
    except Exception as e:
        print("[convert] pillow path skipped:", type(e).__name__, str(e)[:100])
    return _fitz_convert(src, {"jpg": "jpeg", "tif": "tiff"}.get(kind, kind))


def _office_text(path):
    """Word / PowerPoint / Excel -> نص عادي بدون مكتبات إضافية."""
    import zipfile
    import html as _html
    try:
        z = zipfile.ZipFile(path)
    except Exception:
        return None
    names = z.namelist()

    def texts(xml, tag):
        return "".join(re.findall(r"<%s(?: [^>]*)?>(.*?)</%s>" % (tag, tag), xml, re.S))
    out = []
    if "word/document.xml" in names:
        xml = z.read("word/document.xml").decode("utf-8", "ignore")
        for p in re.findall(r"<w:p[ >].*?</w:p>", xml, re.S):
            t = texts(p, "w:t")
            if t.strip():
                out.append(_html.unescape(t))
    elif any(re.match(r"ppt/slides/slide\d+\.xml$", n) for n in names):
        slides = sorted((n for n in names if re.match(r"ppt/slides/slide\d+\.xml$", n)),
                        key=lambda n: int(re.findall(r"\d+", n)[0]))
        for i, n in enumerate(slides, 1):
            out.append(f"--- شريحة {i} ---")
            xml = z.read(n).decode("utf-8", "ignore")
            for p in re.findall(r"<a:p>.*?</a:p>", xml, re.S):
                t = texts(p, "a:t")
                if t.strip():
                    out.append(_html.unescape(t))
    elif "xl/sharedStrings.xml" in names:
        xml = z.read("xl/sharedStrings.xml").decode("utf-8", "ignore")
        for si in re.findall(r"<si>.*?</si>", xml, re.S):
            t = texts(si, "t")
            if t.strip():
                out.append(_html.unescape(t))
    else:
        return None
    return "\n".join(out)


def _decode_text(raw):
    if b"\x00" in raw[:4096] and not raw.startswith((b"\xff\xfe", b"\xfe\xff")):
        raise ApiError("نوع الملف غير مدعوم. ارفع PDF أو صورة أو Word أو PowerPoint أو Excel أو ملفاً نصياً.", 400)
    for enc in ("utf-8-sig", "utf-16", "cp1256"):
        try:
            t = raw.decode(enc)
            if "\x00" not in t:
                return t
        except Exception:
            pass
    return raw.decode("latin-1")


def _text_to_pdf_bytes(text):
    if not text.strip():
        raise ApiError("الملف فارغ أو لا يحتوي نصاً يمكن قراءته.", 400)
    if sum(1 for c in text[:5000] if ord(c) < 9 or 13 < ord(c) < 32) > 50:
        raise ApiError("نوع الملف غير مدعوم. ارفع PDF أو صورة أو Word أو PowerPoint أو Excel أو ملفاً نصياً.", 400)
    d = fitz.open(stream=text.encode("utf-8"), filetype="txt")
    try:
        return d.convert_to_pdf()
    finally:
        d.close()


def to_pdf(src, name, dest):
    """يحوّل أي ملف (PDF، صورة، Word، PowerPoint، Excel، نص، HTML، EPUB...) إلى PDF للقراءة والسؤال."""
    with open(src, "rb") as f:
        head = f.read(16)
    ext = os.path.splitext(name or "")[1].lower().lstrip(".")
    if head.startswith(b"%PDF"):
        os.replace(src, dest)
        return
    kind = next((k for m, k in _IMG_MAGIC if head.startswith(m)), None)
    if kind is None and head[:4] == b"RIFF" and head[8:12] == b"WEBP":
        kind = "webp"
    if kind is None and head[4:8] == b"ftyp":
        kind = "heic"
    if kind is None and ext in _IMG_EXT:
        kind = ext
    pdf = None
    try:
        if kind:
            pdf = _image_to_pdf_bytes(src, kind)
        elif head[:2] == b"PK":
            text = _office_text(src)
            pdf = _text_to_pdf_bytes(text) if text is not None else _fitz_convert(src, ext or None)
        elif ext in ("htm", "html", "xhtml", "svg", "epub", "xps", "oxps", "mobi", "fb2", "cbz"):
            pdf = _fitz_convert(src, ext)
        else:
            with open(src, "rb") as f:
                pdf = _text_to_pdf_bytes(_decode_text(f.read()))
    except ApiError:
        raise
    except Exception as e:
        print("[convert] failed:", type(e).__name__, str(e)[:160])
    if not pdf:
        raise ApiError("تعذّر قراءة هذا النوع من الملفات. جرّب PDF أو صورة أو Word أو ملفاً نصياً.", 400)
    with open(dest, "wb") as f:
        f.write(pdf)
    try:
        os.remove(src)
    except Exception:
        pass


def check_pdf(path):
    try:
        d = fitz.open(path)
        n = len(d)
        d.close()
        return n
    except Exception:
        try:
            os.remove(path)
        except Exception:
            pass
        raise ApiError("الملف ليس PDF صالحاً.", 400)


def warm(path, key):
    """يبني الفهرس ويبدأ OCR في الخلفية للكتب الممسوحة، فيكون الكتاب جاهزاً قبل أول سؤال."""
    try:
        idx = get_index(path, key)
        if len(idx.norm) > SMALL_DOC:
            ensure_ocr(path, key, idx, wait=0)
    except Exception as e:
        print("[warm] failed:", e)


def cleanup_uploads(max_age=12 * 3600):
    now = time.time()
    for fn in os.listdir(UPLOAD_DIR):
        p = os.path.join(UPLOAD_DIR, fn)
        try:
            if now - os.path.getmtime(p) > max_age:
                os.remove(p)
        except Exception:
            pass


def discover_gemini_models():
    """يقرأ الموديلات المتاحة لمفتاحك فعلياً ويختار الأحدث، فلا يتعطل الموقع عند إغلاق موديل قديم."""
    if not gemini_client or GEMINI_MODELS_FROM_ENV:
        return
    try:
        found = []
        for m in gemini_client.models.list():
            name = (getattr(m, "name", "") or "").replace("models/", "")
            acts = getattr(m, "supported_actions", None) or []
            if not name.startswith("gemini-") or "generateContent" not in acts:
                continue
            if any(b in name for b in ("image", "tts", "live", "audio", "embed", "vision", "robot", "computer",
                                       "omni", "gemma", "imagen", "veo", "aqa", "learnlm", "exp", "customtools")):
                continue
            v = re.match(r"gemini-(\d+(?:\.\d+)?)", name)
            if not v:
                continue
            tier = "pro" if "-pro" in name else ("lite" if "lite" in name else ("flash" if "flash" in name else None))
            if tier:
                found.append((float(v.group(1)), "preview" not in name, name, tier))

        def best(tier, n):
            return [f[2] for f in sorted([f for f in found if f[3] == tier], reverse=True)[:n]]
        chosen = best("flash", 2) + best("pro", 1) + best("lite", 1)
        if chosen:
            GEMINI_MODELS[:] = chosen
            print("[gemini] models:", chosen)
    except Exception as e:
        print("[gemini] discovery failed:", type(e).__name__, str(e)[:160])


def _boot_ai():
    discover_gemini_models()
    run_ai_selftest()


@app.on_event("startup")
def _startup():
    def run():
        for fn in sorted(os.listdir(BOOKS_DIR)):
            if fn.lower().endswith(".pdf"):
                p = os.path.join(BOOKS_DIR, fn)
                warm(p, book_key(p))
    threading.Thread(target=run, daemon=True).start()
    threading.Thread(target=_boot_ai, daemon=True).start()


# ═════════════════════════ واجهات API ═════════════════════════
@app.get("/healthz")
async def healthz():
    return {"ok": True}


@app.get("/api/catalog")
def api_catalog():
    return build_catalog()


@app.get("/api/missing")
def api_missing():
    missing = []
    for st in build_catalog()["stages"]:
        for y in st["years"]:
            for t in y["terms"]:
                for s in t["subjects"]:
                    if not s["pdf"]:
                        missing.append({"file": f"{s['code']}.pdf", "title": f"{s['ar']} - {t['ar']} - {y['ar']}"})
    return {"count": len(missing), "files": missing}


@app.get("/api/lessons")
def api_lessons(code: str = Query(...)):
    data = lessons_for(code)
    if data is None:
        return JSONResponse(status_code=404, content={"error_ar": "المادة غير موجودة في الكتالوج."})
    return data


@app.post("/api/admin/lessons")
def admin_lessons(request: Request, key: str = Form(...), code: str = Form(...), text: str = Form("")):
    """دروس مادة من لوحة الإدارة: كل سطر اسم درس، واختيارياً |رابط شرحه. فارغ = حذف التعديل."""
    def go():
        _admin(key, request)
        if code not in all_codes():
            raise ApiError("الكود غير موجود في الكتالوج.", 400)
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|", 1)]
            if not parts[0]:
                continue
            if len(parts) > 1 and parts[1]:
                if not parts[1].startswith(("http://", "https://")):
                    raise ApiError(f"رابط غير صحيح في سطر: {line}", 400)
                rows.append({"title": parts[0], "url": parts[1]})
            else:
                rows.append(parts[0])
        ov = load_lessons_override()
        if rows:
            ov[code] = rows
        else:
            ov.pop(code, None)
        _write_json("lessons.json", ov)
        return {"ok": True, "count": len(rows)}
    return respond(go)


@app.get("/api/book/{code}/pdf")
def api_book_pdf(code: str, solved: int = 0):
    path = book_path(code, bool(solved))
    if not path:
        return JSONResponse(status_code=404, content={"error_ar": "الكتاب غير متوفر حالياً في المكتبة الرقمية."})
    return FileResponse(path, media_type="application/pdf",
                        headers={"Content-Disposition": f'inline; filename="{code}.pdf"'})


@app.get("/api/search")
def search_in_book(request: Request, book_code: str = Query(...), query: str = Query(..., min_length=2, max_length=300), history: str = Query("", max_length=1200)):
    if not rate_ok(request, "ask", 1000):
        return too_many()
    path = book_path(book_code)
    if not path:
        msg = "عذراً، الكتاب غير متوفر حالياً في المكتبة الرقمية."
        return JSONResponse(status_code=404, content={"error": msg, "error_ar": msg, "retry": False})
    return respond(lambda: cached_answer(path, book_key(path), query, history))


@app.post("/api/custom/upload")
def custom_upload(request: Request, file: UploadFile = File(...)):
    if not rate_ok(request, "upload", 6):
        return too_many()

    def go():
        cleanup_uploads()
        tmp = os.path.join(UPLOAD_DIR, uuid.uuid4().hex + ".part")
        sha, size = save_stream(file, tmp)
        final = os.path.join(UPLOAD_DIR, sha + ".pdf")
        if os.path.exists(final):
            os.remove(tmp)
            os.utime(final, None)
        else:
            to_pdf(tmp, file.filename, final)
        pages = check_pdf(final)
        threading.Thread(target=warm, args=(final, sha), daemon=True).start()
        return {"file_id": sha, "pages": pages, "size": size}
    return respond(go)


@app.get("/api/custom/ask")
def custom_ask(request: Request, file_id: str = Query(...), query: str = Query(..., min_length=2, max_length=300), history: str = Query("", max_length=1200)):
    if not rate_ok(request, "ask", 1000):
        return too_many()
    if not re.fullmatch(r"[0-9a-f]{40}", file_id):
        return JSONResponse(status_code=400, content={"error_ar": "معرّف الملف غير صحيح.", "retry": False})
    path = os.path.join(UPLOAD_DIR, file_id + ".pdf")
    if not os.path.exists(path):
        msg = "انتهت صلاحية الملف المرفوع. أعد رفعه من فضلك."
        return JSONResponse(status_code=410, content={"error": msg, "error_ar": msg, "retry": False})
    os.utime(path, None)
    return respond(lambda: cached_answer(path, file_id, query, history))


# ───────────── لوحة الإدارة ─────────────
_ADMIN_FAILS = {}


def _admin(key, request: Request = None):
    if not ADMIN_KEY:
        raise ApiError("اضبط المتغير ADMIN_KEY في إعدادات Render أولاً.", 403)
    ip = client_ip(request) if request else "?"
    now = time.time()
    fails = [t for t in _ADMIN_FAILS.get(ip, []) if now - t < 600]
    if len(fails) >= 8:
        raise ApiError("محاولات خاطئة كثيرة. انتظر 10 دقائق.", 429)
    if not hmac.compare_digest((key or "").encode(), ADMIN_KEY.encode()):
        fails.append(now)
        _ADMIN_FAILS[ip] = fails
        raise ApiError("مفتاح الإدارة غير صحيح.", 403)


def _save_book(up, code, kind):
    if code not in all_codes():
        raise ApiError(f"الكود غير موجود في الكتالوج: {code}", 400)
    dest = os.path.join(BOOKS_DIR, f"{code}{'_solved' if kind == 'solved' else ''}.pdf")
    tmp = dest + ".part"
    save_stream(up, tmp)
    check_pdf(tmp)
    os.replace(tmp, dest)
    threading.Thread(target=warm, args=(dest, book_key(dest)), daemon=True).start()
    return dest


@app.post("/api/admin/upload")
def admin_upload(request: Request, key: str = Form(...), code: str = Form(...), kind: str = Form("pdf"), file: UploadFile = File(...)):
    def go():
        _admin(key, request)
        _save_book(file, code, "solved" if kind == "solved" else "pdf")
        return {"ok": True, "code": code, "kind": kind}
    return respond(go)


@app.post("/api/admin/bulk")
def admin_bulk(request: Request, key: str = Form(...), files: List[UploadFile] = File(...)):
    def go():
        _admin(key, request)
        results = []
        for up in files:
            base = re.sub(r"\.pdf$", "", up.filename or "", flags=re.I)
            kind = "solved" if base.endswith("_solved") else "pdf"
            code = base[:-7] if kind == "solved" else base
            try:
                _save_book(up, code, kind)
                results.append({"file": up.filename, "ok": True})
            except ApiError as e:
                results.append({"file": up.filename, "ok": False, "error": e.msg})
        return {"results": results}
    return respond(go)


@app.post("/api/admin/link")
def admin_link(request: Request, key: str = Form(...), code: str = Form(...), kind: str = Form(...), url: str = Form("")):
    def go():
        _admin(key, request)
        if code not in all_codes() or kind not in ("pdf", "solved", "video"):
            raise ApiError("بيانات غير صحيحة.", 400)
        if url and not url.startswith(("http://", "https://")):
            raise ApiError("الرابط يجب أن يبدأ بـ https://", 400)
        links = load_links()
        entry = links.setdefault(code, {})
        if url:
            entry[kind] = url
        else:
            entry.pop(kind, None)
        save_links(links)
        return {"ok": True}
    return respond(go)


@app.post("/api/admin/catalog")
def admin_catalog(request: Request, key: str = Form(...), group: str = Form(...), text: str = Form("")):
    """تعديل مواد فصل دراسي: كل سطر  slug|الاسم العربي|English name   (فارغ = رجوع للقائمة الافتراضية)."""
    def go():
        _admin(key, request)
        if not _GROUP_RE.match(group):
            raise ApiError("مجموعة غير صحيحة.", 400)
        ov = _catalog_override()
        rows = []
        for line in text.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = [p.strip() for p in line.split("|")]
            if len(parts) < 2 or not _SLUG_RE.match(parts[0]) or not parts[1]:
                raise ApiError(f"سطر غير صحيح: {line}", 400)
            rows.append([parts[0], parts[1], parts[2] if len(parts) > 2 and parts[2] else parts[1]])
        if rows:
            ov[group] = rows
        else:
            ov.pop(group, None)
        _write_json("catalog.json", ov)
        return {"ok": True, "count": len(rows)}
    return respond(go)


@app.get("/api/ai-status")
def ai_status(request: Request, run: int = 0):
    """افتحها في المتصفح: تعرض هل المفاتيح مضبوطة ونتيجة تجربة كل موديل وسبب الفشل. أضف ?run=1 لإعادة التجربة."""
    if run:
        if not rate_ok(request, "aitest", 3):
            return too_many()
        run_ai_selftest()
    return {"anthropic_key": bool(ANTHROPIC_API_KEY), "gemini_key": bool(GEMINI_API_KEY),
            "claude_model": CLAUDE_MODEL, "claude_fallbacks": CLAUDE_FALLBACKS, "gemini_models": GEMINI_MODELS,
            "web_search": WEB_SEARCH, "tested_at": AI_STATUS["at"], "selftest": AI_STATUS["selftest"],
            "recent_errors": LAST_AI_ERRORS[-6:]}


@app.post("/api/admin/ai-test")
def admin_ai_test(request: Request, key: str = Form(...)):
    """يجرّب كل موديل بطلب صغير ويعرض سبب الفشل بالضبط (مفتاح خاطئ، اسم موديل غير صحيح، رصيد...)."""
    def go():
        _admin(key, request)
        pages = [{"label": "[اختبار]", "text": "المطلوب: اكتب كلمة واحدة فقط وهي: تم"}]
        jobs = []
        if client:
            jobs.append(("claude", CLAUDE_MODEL))
            jobs += [("claude", m) for m in CLAUDE_FALLBACKS]
        if gemini_client:
            jobs += [("gemini", m) for m in GEMINI_MODELS]
        results = []
        for provider, model in jobs:
            t0 = time.time()
            try:
                out = (call_claude(pages, "أجب بكلمة واحدة.", 30, model) if provider == "claude"
                       else call_gemini(model, pages, "أجب بكلمة واحدة.", 30))
                results.append({"provider": provider, "model": model, "ok": bool(out),
                                "ms": int((time.time() - t0) * 1000), "error": "" if out else "رد فارغ"})
            except Exception as e:
                results.append({"provider": provider, "model": model, "ok": False,
                                "ms": int((time.time() - t0) * 1000), "error": f"{type(e).__name__}: {str(e)[:220]}"})
        return {"results": results, "anthropic_key": bool(ANTHROPIC_API_KEY), "gemini_key": bool(GEMINI_API_KEY),
                "recent_errors": LAST_AI_ERRORS[-5:]}
    return respond(go)


@app.get("/", response_class=HTMLResponse)
def index():
    return HTMLResponse(content=HTML_PAGE)


@app.get("/admin", response_class=HTMLResponse)
def admin_page():
    return HTMLResponse(content=ADMIN_PAGE)


HTML_PAGE = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="theme-color" content="#0e5a44">
<title>المنصة التعليمية الذكية للمناهج</title>
<link rel="icon" href="data:image/svg+xml,<svg xmlns=%22http://www.w3.org/2000/svg%22 viewBox=%220 0 100 100%22><text y=%22.9em%22 font-size=%2290%22>📜</text></svg>">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;500;600;700&family=Reem+Kufi:wght@500;700&display=swap" rel="stylesheet">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.css">
<script defer src="https://cdn.jsdelivr.net/npm/katex@0.16.11/dist/katex.min.js"></script>
<style>
:root{--green:#0e5a44;--green-d:#06291f;--emerald:#14946d;--gold:#d4af5a;--gold-d:#9a7a2c;--gold-l:#f6e7b8;
--paper:#f5f2e9;--card:#fff;--card2:#faf6e8;--ink:#10201a;--muted:#5d6b64;--line:#e3dcc6;--sh:rgba(6,41,31,.38);
--frieze:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='28' height='14' viewBox='0 0 28 14'%3E%3Cpath d='M0 14L7 0l7 14zM14 14l7-14 7 14z' fill='%23d4af5a'/%3E%3C/svg%3E");
--lattice:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='36' height='36'%3E%3Cpath d='M18 2L34 18 18 34 2 18z' fill='none' stroke='%23fff' stroke-opacity='.13' stroke-width='1.4'/%3E%3Cpath d='M18 11L25 18 18 25 11 18z' fill='%23fff' fill-opacity='.06'/%3E%3C/svg%3E");
--star:url("data:image/svg+xml,%3Csvg xmlns='http://www.w3.org/2000/svg' width='120' height='120' viewBox='0 0 60 60'%3E%3Cg fill='none' stroke='%23d4af5a' stroke-opacity='.42' stroke-width='.8'%3E%3Cpath d='M30 4l6.5 15.5L52 13l-6.5 15.5L60 30l-14.5 1.5L52 47l-15.5-6.5L30 56l-6.5-15.5L8 47l6.5-15.5L0 30l14.5-1.5L8 13l15.5 6.5z'/%3E%3Ccircle cx='30' cy='30' r='9'/%3E%3C/g%3E%3C/svg%3E")}
@media (prefers-color-scheme:dark){:root{--paper:#06110c;--card:#0e1f17;--card2:#13291f;--ink:#eef3ef;--muted:#9db3a8;--line:#1e3a2d;--sh:rgba(0,0,0,.7)}}
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
html{-webkit-text-size-adjust:100%;scroll-behavior:smooth}
body{margin:0;min-height:100vh;color:var(--ink);font-family:'IBM Plex Sans Arabic','Tajawal',system-ui,sans-serif;line-height:1.7;
background:radial-gradient(900px 420px at 100% -8%,rgba(20,148,109,.22),transparent 60%),radial-gradient(700px 380px at 0 18%,rgba(212,175,90,.16),transparent 60%),var(--paper);background-attachment:fixed}
button,input{font:inherit;color:inherit}
button{cursor:pointer;border:0;background:none;padding:0;text-align:start}
a{color:inherit}
:focus-visible{outline:3px solid var(--gold);outline-offset:3px}
.k{font-family:'Reem Kufi','IBM Plex Sans Arabic',sans-serif}
.top{position:relative;overflow:hidden;background:linear-gradient(135deg,#06291f 0%,#0e5a44 58%,#14946d 100%);color:#fff;padding:calc(18px + env(safe-area-inset-top,0px)) 18px 28px;margin-bottom:18px}
.top::before{content:"";position:absolute;inset:0;background:var(--lattice);opacity:.9}
.top::after{content:"";position:absolute;inset-inline:0;bottom:0;height:12px;background:var(--frieze) repeat-x;background-size:24px 12px}
.top-in{position:relative;z-index:1;max-width:640px;margin:0 auto;display:flex;align-items:center;gap:12px;justify-content:space-between}
.top h1{margin:0;font-size:1.4rem;line-height:1.35;font-weight:700;background:linear-gradient(90deg,#fff3c9,#d4af5a);-webkit-background-clip:text;background-clip:text;color:transparent;display:flex;align-items:center;gap:10px}
.top h1::before{content:"📜";font-size:1.15rem;width:40px;height:40px;flex:none;display:grid;place-items:center;border-radius:50% 50% 12px 12px;background:rgba(255,255,255,.12);border:1.5px solid var(--gold);-webkit-text-fill-color:initial}
.top p{margin:2px 0 0;font-size:.8rem;color:#c3dacf}
.lang{border:1.5px solid var(--gold);color:var(--gold-l);border-radius:999px;padding:5px 16px;font-weight:600;white-space:nowrap;background:rgba(255,255,255,.08);backdrop-filter:blur(6px)}
.wrap{max-width:640px;margin:0 auto;padding:12px 16px calc(120px + env(safe-area-inset-bottom,0px))}
.wrap>*{animation:rise .45s cubic-bezier(.2,.8,.2,1) both}
.wrap>*:nth-child(2){animation-delay:.06s}.wrap>*:nth-child(3){animation-delay:.12s}
@keyframes rise{from{opacity:0;transform:translateY(14px)}to{opacity:1;transform:none}}
.pathbar{display:flex;align-items:center;gap:10px;margin-bottom:14px}
.back{flex:none;width:44px;height:44px;display:grid;place-items:center;border-radius:50%;background:linear-gradient(145deg,var(--emerald),var(--green-d));border:2px solid var(--gold);box-shadow:0 6px 14px -6px var(--sh)}
.back svg{width:20px;height:20px;stroke:var(--gold-l);fill:none;stroke-width:2.6;stroke-linecap:round;stroke-linejoin:round}
body[dir=rtl] .back svg{transform:scaleX(-1)}
.crumbs{display:flex;gap:6px;overflow-x:auto;white-space:nowrap;font-size:.78rem;scrollbar-width:none;flex:1}
.crumbs::-webkit-scrollbar{display:none}
.crumbs span{background:var(--card);border:1px solid var(--line);border-radius:999px;padding:2px 13px}
.crumbs span:last-child{background:linear-gradient(90deg,var(--gold-l),var(--gold));color:#3a2b08;border-color:var(--gold);font-weight:700}
h2.h{font-size:1.55rem;margin:6px 0 16px;line-height:1.4}
.hero{position:relative;overflow:hidden;color:#fff;border-radius:30px;padding:28px 22px 24px;margin-bottom:26px;
background:radial-gradient(500px 260px at 0 0,rgba(20,148,109,.7),transparent 60%),linear-gradient(145deg,#06291f,#0b4634 55%,#0e5a44);
border:1px solid rgba(212,175,90,.55);box-shadow:0 22px 40px -22px var(--sh),inset 0 0 0 5px rgba(6,41,31,.5),inset 0 0 0 6px rgba(212,175,90,.35)}
.hero::before{content:"";position:absolute;inset:0;background:var(--lattice);opacity:.8}
.hero>*{position:relative}
.hero h2{margin:0 0 8px;font-size:2.25rem;line-height:1.25;max-width:72%;background:linear-gradient(90deg,#fff3c9,#d4af5a 70%);-webkit-background-clip:text;background-clip:text;color:transparent}
.hero p{margin:0 0 18px;color:#d3e4db;font-size:.93rem;max-width:74%}
.arch{position:absolute!important;inset-inline-end:-46px;top:-40px;width:210px;height:210px;background:var(--star) center/contain no-repeat;animation:spin 60s linear infinite;pointer-events:none}
.arch svg{display:none}
@keyframes spin{to{transform:rotate(360deg)}}
.cta{display:inline-flex;align-items:center;gap:8px;background:linear-gradient(180deg,#f0cf7a,#d4af5a);color:#2b2108;font-weight:700;border-radius:16px;padding:12px 20px;box-shadow:0 5px 0 #8c6d27,0 14px 22px -10px rgba(0,0,0,.6)}
.cta:active{transform:translateY(4px);box-shadow:0 1px 0 #8c6d27}
.cta svg{width:20px;height:20px;stroke:currentColor;fill:none;stroke-width:2.4;stroke-linecap:round;stroke-linejoin:round}
.stats{display:flex;gap:10px;margin-top:20px}
.stat{flex:1;text-align:center;padding:9px 4px;border-radius:16px;background:rgba(255,255,255,.08);border:1px solid rgba(212,175,90,.35);backdrop-filter:blur(6px)}
.stat b{display:block;font-family:'Reem Kufi',sans-serif;font-size:1.5rem;line-height:1.2;color:var(--gold-l)}
.stat span{font-size:.72rem;color:#c3dacf}
.sec{display:flex;align-items:center;gap:10px;font-size:1.25rem;margin:0 0 14px}
.sec::after{content:"";flex:1;height:12px;background:var(--frieze) repeat-x;background-size:24px 12px;opacity:.65}
.stack{display:grid;gap:16px}
.stage{position:relative;overflow:hidden;display:flex;align-items:center;gap:16px;width:100%;padding:22px 18px 30px;border-radius:26px;color:#fff;
background:var(--lattice),linear-gradient(135deg,var(--c),color-mix(in srgb,var(--c) 45%,#000));box-shadow:0 16px 28px -16px var(--sh);border:1px solid rgba(255,255,255,.14)}
.stage::before{content:"";position:absolute;inset-inline-end:-30px;top:-30px;width:150px;height:150px;background:var(--star) center/contain no-repeat;opacity:.55}
.stage::after{content:"";position:absolute;inset-inline:0;bottom:0;height:10px;background:var(--frieze) repeat-x;background-size:20px 10px}
.stage>*{position:relative}
.stage .n{font-size:3.4rem;line-height:1;min-width:58px;text-align:center;color:transparent;-webkit-text-stroke:1.5px var(--gold);text-shadow:0 0 22px rgba(212,175,90,.5)}
.stage b{display:block;font-size:1.2rem;line-height:1.35}
.stage small{color:#d6e4dd}
.stage .go{margin-inline-start:auto;font-size:1.7rem;color:var(--gold-l)}
body[dir=rtl] .stage .go{transform:scaleX(-1)}
.stage:active,.cover:active,.archc:active,.row:active{transform:scale(.982)}
@media (hover:hover){.stage:hover,.cover:hover,.archc:hover,.row:hover{transform:translateY(-3px)}}
.stage,.cover,.archc,.row{transition:transform .2s,box-shadow .2s}
.duo{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.archc{display:flex;flex-direction:column;align-items:center;justify-content:space-between;text-align:center;min-height:160px;padding:24px 10px 14px;
background:linear-gradient(180deg,var(--card),var(--card2));border:2px solid var(--c,var(--green));border-radius:64px 64px 18px 18px;box-shadow:inset 0 0 0 4px var(--card),inset 0 0 0 5px var(--gold),0 12px 22px -16px var(--sh)}
.archc i{font-style:normal;font-size:3rem;line-height:1;color:var(--c,var(--green))}
.archc b{font-weight:600;font-size:.95rem;line-height:1.4}
.archc small{display:block;color:var(--muted);font-size:.78rem;font-weight:400}
.covers{display:grid;grid-template-columns:1fr 1fr;gap:14px}
.cover{position:relative;overflow:hidden;display:flex;flex-direction:column;justify-content:space-between;gap:10px;min-height:184px;padding:24px 14px 12px;color:#fff;
background:var(--lattice),linear-gradient(150deg,var(--c),color-mix(in srgb,var(--c) 40%,#000));border-radius:16px 24px 24px 16px;border-inline-start:10px solid rgba(0,0,0,.3);box-shadow:0 14px 22px -14px var(--sh)}
body[dir=rtl] .cover{border-radius:24px 16px 16px 24px}
.cover::before{content:"";position:absolute;inset-inline:0;top:0;height:8px;background:var(--frieze) repeat-x;background-size:16px 8px;transform:scaleY(-1)}
.cover::after{content:"";position:absolute;inset-inline-end:-26px;bottom:-26px;width:110px;height:110px;background:var(--star) center/contain no-repeat;opacity:.5}
.cover>*{position:relative;z-index:1}
.cover .em{width:50px;height:50px;display:grid;place-items:center;font-size:1.65rem;background:rgba(255,255,255,.16);border:1.5px solid rgba(246,231,184,.75);border-radius:50% 50% 14px 14px;box-shadow:0 0 18px rgba(212,175,90,.35)}
.cover b{font-family:'Reem Kufi',sans-serif;font-size:1.08rem;line-height:1.45;font-weight:700}
.chips{display:flex;gap:6px}
.ch{width:28px;height:28px;display:grid;place-items:center;border-radius:9px;background:rgba(255,255,255,.13)}
.ch svg{width:16px;height:16px;stroke:rgba(255,255,255,.5);fill:none;stroke-width:2.2;stroke-linecap:round;stroke-linejoin:round}
.ch.on{background:linear-gradient(180deg,#f0cf7a,var(--gold))}
.ch.on svg{stroke:#2b2108}
.cover.off{filter:saturate(.4) brightness(.92)}
.shero{position:relative;overflow:hidden;display:flex;align-items:center;gap:16px;padding:24px 18px 28px;margin-bottom:18px;color:#fff;
background:var(--lattice),linear-gradient(145deg,var(--c),color-mix(in srgb,var(--c) 40%,#000));border-radius:28px;box-shadow:0 18px 30px -18px var(--sh)}
.shero::before{content:"";position:absolute;inset-inline-end:-40px;top:-40px;width:180px;height:180px;background:var(--star) center/contain no-repeat;animation:spin 70s linear infinite}
.shero::after{content:"";position:absolute;inset-inline:0;bottom:0;height:10px;background:var(--frieze) repeat-x;background-size:20px 10px}
.shero>*{position:relative}
.shero .em{width:72px;height:72px;flex:none;display:grid;place-items:center;font-size:2.3rem;background:rgba(255,255,255,.15);border:2px solid var(--gold);border-radius:50% 50% 16px 16px;box-shadow:0 0 26px rgba(212,175,90,.4)}
.shero h2{margin:0;font-size:1.5rem;line-height:1.35;color:var(--gold-l)}
.shero p{margin:2px 0 0;font-size:.85rem;color:#e0ece6}
.row{position:relative;overflow:hidden;display:flex;align-items:center;gap:14px;width:100%;padding:15px 16px;margin-bottom:12px;text-decoration:none;background:var(--card);border:1px solid var(--line);border-radius:20px;box-shadow:0 10px 18px -14px var(--sh)}
.row .ic{flex:none;width:48px;height:48px;display:grid;place-items:center;border-radius:15px;background:linear-gradient(145deg,var(--gold-l),var(--gold))}
.row .ic svg{width:25px;height:25px;stroke:#1d2a14;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.row b{display:block;font-weight:700;line-height:1.4}
.row small{display:block;color:var(--muted);font-size:.8rem;line-height:1.4}
.row .ar{margin-inline-start:auto;color:var(--gold);font-size:1.4rem;font-weight:700}
body[dir=rtl] .row .ar{transform:scaleX(-1)}
.row.ai{color:#2b2108;background:linear-gradient(135deg,#f6dc8c,#d4af5a 60%,#b98f35);border-color:#8c6d27;box-shadow:0 6px 0 #8c6d27,0 18px 26px -14px rgba(0,0,0,.6)}
.row.ai::after{content:"";position:absolute;top:0;bottom:0;width:60px;inset-inline-start:-80px;background:linear-gradient(100deg,transparent,rgba(255,255,255,.6),transparent);animation:shine 3.2s ease-in-out infinite}
@keyframes shine{to{inset-inline-start:120%}}
.row.ai .ic{background:var(--green-d)}
.row.ai .ic svg{stroke:var(--gold-l)}
.row.ai small{color:#4a3a10}
.row.ai .ar{color:var(--green-d)}
.row.off{background:var(--card2);box-shadow:none;color:var(--muted);pointer-events:none;opacity:.7}
.row.off .ic{background:var(--line)}.row.off .ic svg{stroke:var(--muted)}
.hint{color:var(--muted);font-size:.82rem;margin:8px 2px 14px}
.field{margin-bottom:16px}
.field>label{display:block;font-weight:600;margin-bottom:8px}
.inp{width:100%;padding:16px 18px;font-size:1.02rem;background:var(--card);color:var(--ink);border:1.5px solid var(--line);border-radius:18px;box-shadow:0 8px 16px -14px var(--sh)}
.inp:focus{outline:none;border-color:var(--emerald);box-shadow:0 0 0 4px rgba(20,148,109,.2)}
.drop{display:flex;flex-direction:column;align-items:center;gap:4px;text-align:center;padding:26px 14px;cursor:pointer;background:var(--card);border:2px dashed var(--gold);border-radius:24px;transition:background .2s}
.drop:hover{background:var(--card2)}
.drop input{position:absolute;opacity:0;width:1px;height:1px}
.drop svg{width:38px;height:38px;stroke:var(--emerald);fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.drop b{font-size:1.05rem}.drop small{color:var(--muted)}
.upst{margin:12px 0 16px}
.prog{height:12px;border-radius:99px;background:var(--line);overflow:hidden}
.prog i{display:block;height:100%;width:0;background:linear-gradient(90deg,var(--emerald),var(--gold));transition:width .2s}
.okchip{display:flex;align-items:center;gap:8px;background:rgba(20,148,109,.14);border:1px solid var(--emerald);color:var(--emerald);border-radius:16px;padding:10px 14px;font-weight:600}
.errchip{background:rgba(200,60,40,.12);border:1px solid #d98a7e;color:#b23a2a;border-radius:16px;padding:10px 14px}
.btn{width:100%;display:block;text-align:center;background:linear-gradient(180deg,var(--emerald),var(--green));color:var(--gold-l);font-weight:700;font-size:1.06rem;padding:16px;border-radius:18px;box-shadow:0 6px 0 var(--green-d),0 16px 24px -12px var(--sh)}
.btn:active{transform:translateY(5px);box-shadow:0 1px 0 var(--green-d)}
.btn:disabled{opacity:.55;cursor:not-allowed}
.btn.alt{background:var(--card);color:var(--emerald);border:2px solid var(--emerald);box-shadow:none;margin-top:12px}
#out{margin-top:22px}
.loading{padding:18px;background:var(--card);border:1px solid var(--line);border-radius:24px}
.loading p{margin:0 0 14px;font-weight:600;text-align:center;color:var(--emerald)}
.sk{height:14px;border-radius:8px;margin-bottom:10px;background:linear-gradient(90deg,var(--line) 25%,var(--card2) 50%,var(--line) 75%);background-size:200% 100%;animation:sh 1.1s linear infinite}
.sk:nth-of-type(2){width:82%}.sk:nth-of-type(3){width:55%}
.sk.img{height:190px;border-radius:14px;margin-top:16px}
@keyframes sh{to{background-position:-200% 0}}
@media (prefers-reduced-motion:reduce){.sk,.arch,.shero::before,.row.ai::after{animation:none}.prog i{transition:none}.wrap>*{animation:none}}
.res{position:relative;background:var(--card);border:1px solid var(--line);border-radius:28px;padding:20px 18px 18px;box-shadow:0 20px 34px -22px var(--sh);overflow:hidden}
.res::before{content:"";position:absolute;inset-inline:0;top:0;height:5px;background:linear-gradient(90deg,var(--emerald),var(--gold),var(--emerald))}
.rtop{display:flex;align-items:center;gap:16px;margin:6px 0 14px}
.med{flex:none;width:88px;height:88px;display:grid;place-items:center;align-content:center;border-radius:50%;background:radial-gradient(circle at 30% 25%,var(--emerald),var(--green-d));color:var(--gold-l);outline:3px solid var(--gold);outline-offset:3px;line-height:1.1;animation:pulse 2.4s ease-in-out infinite}
@keyframes pulse{0%,100%{box-shadow:0 0 0 0 rgba(212,175,90,.45)}50%{box-shadow:0 0 0 12px rgba(212,175,90,0)}}
.med small{font-size:.7rem}.med b{font-size:2rem;font-family:'Reem Kufi',sans-serif}
.rtop .fp{font-size:.82rem;color:var(--muted)}
.atext{margin:0 0 14px;font-size:1.1rem;line-height:2;white-space:pre-wrap;animation:rise .5s both}
blockquote{margin:0 0 16px;padding:12px 14px;background:rgba(212,175,90,.14);border-inline-start:5px solid var(--gold);border-radius:12px;font-size:.95rem}
blockquote small{display:block;color:var(--muted);font-weight:600;margin-bottom:2px}
.note{background:rgba(212,175,90,.16);border:1px solid var(--gold);border-radius:14px;padding:8px 12px;font-size:.85rem;margin:0 0 14px}
figure{margin:0}
figure img{display:block;width:100%;border:3px double var(--gold);border-radius:10px;cursor:zoom-in;background:#fff}
figcaption{text-align:center;color:var(--muted);font-size:.78rem;margin-top:8px}
.err{background:rgba(200,60,40,.1);border:1px solid #d98a7e;color:#b23a2a;border-radius:20px;padding:16px}
.err p{margin:0}
.nav{position:fixed;z-index:30;bottom:calc(14px + env(safe-area-inset-bottom,0px));left:50%;transform:translateX(-50%);width:min(92%,400px);
display:flex;padding:6px;gap:4px;background:rgba(6,41,31,.82);backdrop-filter:blur(14px) saturate(1.4);border:1.5px solid var(--gold);border-radius:28px;box-shadow:0 18px 30px -10px rgba(0,0,0,.6)}
.nav button{flex:1;display:flex;flex-direction:column;align-items:center;padding:7px 4px;border-radius:22px;font-size:.72rem;font-weight:600;text-align:center;color:#b8d0c5;transition:background .2s}
.nav button svg{width:24px;height:24px;stroke:currentColor;fill:none;stroke-width:2;stroke-linecap:round;stroke-linejoin:round}
.nav button.on{background:linear-gradient(180deg,#f0cf7a,var(--gold));color:#2b2108}
#zoom{position:fixed;inset:0;background:rgba(3,12,8,.96);overflow:auto;display:none;z-index:50;padding:12px}
#zoom.on{display:block}
#zoom img{display:block;width:max(100%,900px);margin:46px auto 0;border-radius:6px;touch-action:pan-x pan-y pinch-zoom}
#zoom button{position:fixed;top:calc(10px + env(safe-area-inset-top,0px));inset-inline-start:12px;background:var(--gold);color:#2b2108;border-radius:999px;padding:6px 18px;font-weight:700;z-index:51}
.aiwait{display:flex;align-items:center;gap:10px;margin:0 0 12px;padding:10px 14px;border-radius:14px;background:rgba(20,148,109,.12);border:1px solid var(--emerald);color:var(--emerald);font-weight:600;font-size:.92rem}
.aiwait .dot{width:10px;height:10px;border-radius:50%;background:var(--gold);animation:pulse 1.2s ease-in-out infinite;flex:none}
.okchip{flex-wrap:wrap;justify-content:space-between}
.okchip bdi{flex-basis:100%;font-size:.78rem;font-weight:400;opacity:.8;overflow-wrap:anywhere;direction:ltr;text-align:start}
.crumbs span{max-width:56vw;overflow:hidden;text-overflow:ellipsis}
.shero::before{opacity:.45}
.top h1{font-size:1.3rem}
.res blockquote{white-space:pre-line}
/* تخفيف الزخارف والخطوط */
.k,.cover b,.stat b,.med b,.stage .n,.top h1,.hero h2,.shero h2,h2.h,.crumbs span{font-family:'IBM Plex Sans Arabic',system-ui,sans-serif!important;letter-spacing:0}
.k,h2.h,.hero h2,.shero h2,.stage b,.cover b,.top h1{font-weight:700}
.top::before,.hero::before,.arch,.stage::before,.cover::after,.shero::before,.row.ai::after,.top h1::before{display:none!important}
.top h1{background:none;-webkit-text-fill-color:var(--gold-l);color:var(--gold-l);font-size:1.2rem}
.hero h2{background:none;-webkit-text-fill-color:var(--gold-l);color:var(--gold-l);font-size:2rem}
.hero{box-shadow:0 18px 32px -22px var(--sh);border:1px solid rgba(212,175,90,.35);background:linear-gradient(145deg,#06291f,#0e5a44)}
.stage{background:linear-gradient(135deg,var(--c),color-mix(in srgb,var(--c) 55%,#000))}
.cover{background:linear-gradient(150deg,var(--c),color-mix(in srgb,var(--c) 50%,#000))}
.shero{background:linear-gradient(145deg,var(--c),color-mix(in srgb,var(--c) 50%,#000))}
.top::after,.stage::after,.shero::after,.cover::before{opacity:.3;height:5px;background-size:12px 6px}
.sec::after{background:linear-gradient(90deg,var(--gold),transparent);height:2px;opacity:.5}
.archc{box-shadow:0 10px 20px -16px var(--sh);border-radius:52px 52px 18px 18px}
.stage .n{-webkit-text-stroke:0;color:var(--gold-l);text-shadow:none;font-size:2.8rem}
.cover .em,.shero .em{box-shadow:none;border-radius:50%}
.vchip{margin:0 0 10px;font-size:.82rem;font-weight:600;color:var(--emerald)}
.res .hint[dir=ltr]{font-size:.72rem;opacity:.8;overflow-wrap:anywhere}
.math{direction:ltr;text-align:center;margin:10px 0;padding:12px 8px;background:rgba(212,175,90,.10);border:1px solid var(--line);border-radius:14px;overflow-x:auto;white-space:nowrap}
.math .katex{font-size:1.25em}
.imath{direction:ltr;unicode-bidi:isolate;white-space:nowrap}
</style>
</head>
<body>
<header class="top"><div class="top-in">
  <div><h1 class="k" id="ttl"></h1><p id="sub"></p></div>
  <button class="lang" id="lang" onclick="toggleLang()"></button>
</div></header>
<main class="wrap" id="app"></main>
<nav class="nav" id="nav" aria-label="main"></nav>
<div id="zoom" onclick="this.classList.remove('on')"><button type="button" id="zclose"></button><img id="zimg" alt=""></div>

<script>
const T={
ar:{title:'المنصة التعليمية الذكية للمناهج',sub:'اسأل كتابك المدرسي واحصل على الإجابة مع رقم الصفحة',
heroT:'اسأل كتابك<br>يجيبك بالصفحة',heroBtn:'ارفع كتابك واسأل',home:'الرئيسية',upload:'ارفع كتابك',lang:'English',
pickStage:'اختر مرحلتك',pickYear:'اختر الصف',pickTerm:'اختر الفصل الدراسي',pickSubject:'اختر المادة',yearsN:'سنوات دراسية',subjectsN:'مواد',
customTitle:'ارفع كتابك الخاص',customSub:'أي ملف (PDF، صورة، Word، PowerPoint، Excel، نص...) بأي حجم حتى 500 ميجابايت. ارفعه مرة واحدة واسأل عنه بقدر ما تريد.',
dropT:'اختر ملفاً أو صورة',dropS:'الحد الأعلى 500 ميجابايت',uploading:'جاري الرفع',ready:'الكتاب جاهز',pagesN:'صفحة',tooBig:'حجم الملف أكبر من 500 ميجابايت.',
ask:'اسأل الكتاب بالذكاء الاصطناعي',askHint:'إجابة سريعة مع رقم الصفحة وتظليل الجواب',
book:'الكتاب (بدون حل)',bookHint:'افتح الكتاب PDF كاملاً',bookIen:'الكتاب من منصة عين',bookIenHint:'الملف لم يُضف بعد، افتح المصدر الرسمي',
solved:'الكتاب محلول',solvedHint:'الكتاب مع الحلول',videos:'شرح الكتاب',videosHint:'اختر الدرس ويحوّلك لشرحه في قناة عين',pickLesson:'اختر الدرس',allLessons:'شرح الكتاب كاملًا في قناة عين',lessonFilter:'ابحث عن درس…',noLessons:'دروس هذه المادة لم تُضف بعد. اكتب اسم الدرس وسنبحث لك عنه في قناة عين.',lessonName:'اسم الدرس',searchEin:'ابحث في قناة عين',loadingLessons:'جاري تحميل الدروس…',lessonsErr:'تعذّر تحميل الدروس. أعد المحاولة.',
soon:'قريباً',notAvail:'ملف هذا الكتاب لم يُضف بعد',qLabel:'اكتب سؤالك',qPh:'مثال: ما هو قانون كبلر الأول؟',
search:'ابحث في الكتاب',page:'الصفحة',pdfPage:'ترتيبها في الملف',fromBook:'من نص الكتاب',pageCap:'اضغط على الصفحة لتكبيرها',retry:'أعد المحاولة',close:'إغلاق',
l1:'أبحث في صفحات الكتاب…',l2:'أقرأ الصفحات الأقرب لسؤالك…',l3:'أجهّز الإجابة…',l4:'الكتاب كبير، أجهّز صفحاته لأول مرة…',
errServer:'تعذّر الاتصال بالخادم. أعد المحاولة بعد لحظات.',errSlow:'استغرق الرد وقتاً طويلاً. أعد المحاولة.',errNet:'تحقق من اتصالك بالإنترنت ثم أعد المحاولة.',aiThinking:'الذكاء الاصطناعي يصيغ لك الإجابة…',aiFail:'تعذّر توليد الإجابة الآن، وهذه أقرب فقرة في الكتاب لسؤالك.',verified:'تم التحقق من الإجابة بالبحث في الإنترنت'},
en:{title:'Smart Curriculum Platform',sub:'Ask your textbook and get the answer with the page number',
heroT:'Ask your book<br>get the page',heroBtn:'Upload a book and ask',home:'Home',upload:'Upload',lang:'عربي',
pickStage:'Choose your stage',pickYear:'Choose a grade',pickTerm:'Choose a semester',pickSubject:'Choose a subject',yearsN:'academic years',subjectsN:'subjects',
customTitle:'Upload your own book',customSub:'Any file (PDF, image, Word, PowerPoint, Excel, text...) of any size up to 500 MB. Upload once, ask as much as you like.',
dropT:'Choose a file or image',dropS:'Up to 500 MB',uploading:'Uploading',ready:'Book ready',pagesN:'pages',tooBig:'File is larger than 500 MB.',
ask:'Ask the book with AI',askHint:'Quick answer with page number and highlight',
book:'Textbook (without solutions)',bookHint:'Open the full PDF',bookIen:'Book on Ein platform',bookIenHint:'File not added yet, open the official source',
solved:'Solved book',solvedHint:'Textbook with solutions',videos:'Book explanation',videosHint:'Pick a lesson and go to its Ein explanation',pickLesson:'Pick a lesson',allLessons:'Full book explanation on the Ein channel',lessonFilter:'Search lessons…',noLessons:'Lessons for this subject are not added yet. Type a lesson name and we will search the Ein channel.',lessonName:'Lesson name',searchEin:'Search the Ein channel',loadingLessons:'Loading lessons…',lessonsErr:'Could not load lessons. Try again.',
soon:'Soon',notAvail:'This book file has not been added yet',qLabel:'Type your question',qPh:'e.g. What is Kepler’s first law?',
search:'Search the book',page:'Page',pdfPage:'File page',fromBook:'From the book',pageCap:'Tap the page to zoom',retry:'Try again',close:'Close',
l1:'Searching the book pages…',l2:'Reading the closest pages…',l3:'Preparing the answer…',l4:'Big book, preparing its pages for the first time…',
errServer:'Could not reach the server. Try again in a moment.',errSlow:'The reply took too long. Try again.',errNet:'Check your connection and try again.',aiThinking:'AI is writing your answer…',aiFail:'Could not generate the answer now; this is the closest passage in the book.',verified:'Verified with an internet search'}};

const state={lang:'ar',cat:null,view:'home',stage:null,year:null,term:null,subject:null,custom:null,up:{mode:'idle'},lessons:null,lessonsCode:null};
const ADMIN=new URLSearchParams(location.search).has('admin');
const $=id=>document.getElementById(id);
const t=k=>T[state.lang][k]||k;
const nm=o=>o[state.lang]||o.ar;
const esc=s=>String(s==null?'':s).replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const STAGE={primary:'#0e5a44',intermediate:'#27396b',secondary:'#8f3a2a'};
const PAL=['#0e5a44','#27396b','#8f3a2a','#6b4a1f','#1f6f78','#5b2f6e','#3d5a1e','#7a2e4a'];
const EMO={quran:'📗',islamic:'🕋',lugati:'✍️',arabic:'✍️',kafaayat:'🗣️',math:'➗',science:'🔬',english:'🔤',social:'🌍',digital:'💻',tech:'💻',
art:'🎨',pep:'⚽',pe:'⚽',health:'💪',life:'🏡',physics:'⚛️',chem:'🧪',bio:'🧬',critical:'🧠',env:'🌿',history:'🏛️',earth:'🪐',research:'🔎',elective:'⭐'};
const slugOf=c=>c.replace(/^[a-z]\d_t\d_/,'');
const emo=c=>EMO[slugOf(c)]||'📘';
function colorOf(code){let h=0;for(const ch of slugOf(code))h=(h*31+ch.charCodeAt(0))%PAL.length;return PAL[h]}
const S=()=>state.cat.stages.find(s=>s.id===state.stage);
const Y=()=>S().years[state.year];
const Tm=()=>Y().terms[state.term];
const Sub=()=>Tm().subjects[state.subject];
const ICON={
 book:'<path d="M4 19.5V5a2 2 0 0 1 2-2h14v16H6a2 2 0 0 0-2 2zm0 0A2 2 0 0 0 6 21h14"/>',
 check:'<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>',
 spark:'<path d="M12 3l1.9 5.1L19 10l-5.1 1.9L12 17l-1.9-5.1L5 10l5.1-1.9z"/><path d="M19 16v4M17 18h4"/>',
 play:'<circle cx="12" cy="12" r="9"/><path d="M10 8.5v7l6-3.5z"/>',
 home:'<path d="M4 11l8-7 8 7v9a1 1 0 0 1-1 1h-4v-6H9v6H5a1 1 0 0 1-1-1z"/>',
 up:'<path d="M12 16V4M7 9l5-5 5 5M5 20h14"/>',
 globe:'<circle cx="12" cy="12" r="9"/><path d="M3 12h18M12 3c3 3 3 15 0 18M12 3c-3 3-3 15 0 18"/>',
 back:'<path d="M9 5l7 7-7 7"/>',
 ext:'<path d="M14 4h6v6M20 4l-9 9M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>'};
const ico=n=>`<svg viewBox="0 0 24 24" aria-hidden="true">${ICON[n]}</svg>`;

const PARENT={years:'home',terms:'years',subjects:'terms',subject:'subjects',lessons:'subject',ask:'subject',custom:'home'};
function go(view,patch){
  Object.assign(state,patch||{});state.view=view;
  history.pushState({view,stage:state.stage,year:state.year,term:state.term,subject:state.subject},'');
  render();window.scrollTo(0,0);
}
function back(){go(PARENT[state.view]||'home')}
window.addEventListener('popstate',e=>{if(e.state){Object.assign(state,e.state)}else{state.view='home'}render()});
function toggleLang(){state.lang=state.lang==='ar'?'en':'ar';render()}

const ORDER=['home','years','terms','subjects','subject','lessons','ask'];
function crumbs(){
  const items=[];
  if(state.view==='custom'){items.push(t('customTitle'))}
  else{
    const i=ORDER.indexOf(state.view);
    if(i>=1)items.push(nm(S()));
    if(i>=2)items.push(nm(Y()));
    if(i>=3)items.push(nm(Tm()));
    if(i>=4)items.push(nm(Sub()));
    if(state.view==='lessons')items.push(t('pickLesson'));
    if(state.view==='ask')items.push(t('ask'));
  }
  return `<div class="pathbar"><button class="back" onclick="back()" aria-label="back">${ico('back')}</button><div class="crumbs">${items.map(x=>`<span>${esc(x)}</span>`).join('')}</div></div>`;
}
const chip=(on,ic)=>`<span class="ch ${on?'on':''}">${ico(ic)}</span>`;
const rowA=(href,ic,title,hint,cls)=>`<a class="row ${cls||''}" href="${esc(href)}" target="_blank" rel="noopener"><span class="ic">${ico(ic)}</span><span><b>${title}</b><small>${hint}</small></span><span class="ar">‹</span></a>`;
const rowOff=(ic,title,hint)=>`<div class="row off"><span class="ic">${ico(ic)}</span><span><b>${title}</b><small>${hint}</small></span></div>`;
const rowBtn=(fn,ic,title,hint)=>`<button class="row" onclick="${fn}"><span class="ic">${ico(ic)}</span><span><b>${title}</b><small>${hint}</small></span><span class="ar">‹</span></button>`;

function heroStats(){
  const n=state.cat.stages.reduce((a,s)=>a+s.years.reduce((b,y)=>b+y.terms.reduce((c,tm)=>c+tm.subjects.length,0),0),0);
  const L=state.lang==='ar'?['مراحل','مادة','ذكاء اصطناعي']:['stages','subjects','AI'];
  return `<div class="stats"><div class="stat"><b>3</b><span>${L[0]}</span></div><div class="stat"><b>${n}</b><span>${L[1]}</span></div><div class="stat"><b>⚡</b><span>${L[2]}</span></div></div>`}
const views={
 home(){
  return `<section class="hero"><h2 class="k">${t('heroT')}</h2><p>${t('sub')}</p><button class="cta" onclick="go('custom')">${ico('up')}${t('heroBtn')}</button>${heroStats()}<div class="arch">${ico('spark')}</div></section>
  <h3 class="sec k">${t('pickStage')}</h3><div class="stack">`+
   state.cat.stages.map(s=>`<button class="stage" style="--c:${STAGE[s.id]}" onclick="go('years',{stage:'${s.id}'})"><span class="n k">${s.years.length}</span><span><b class="k">${esc(nm(s))}</b><small>${t('yearsN')}</small></span><span class="go">‹</span></button>`).join('')+`</div>`;
 },
 years(){
  return `<h2 class="h k">${t('pickYear')}</h2><div class="duo">`+
   S().years.map((y,i)=>`<button class="archc" style="--c:${STAGE[state.stage]}" onclick="go('terms',{year:${i}})"><i class="k">${y.n}</i><b>${esc(nm(y))}</b></button>`).join('')+`</div>`;
 },
 terms(){
  return `<h2 class="h k">${t('pickTerm')}</h2><div class="duo">`+
   Y().terms.map((tm,i)=>`<button class="archc" style="--c:${i?'#8f3a2a':'#0e5a44'};min-height:190px" onclick="go('subjects',{term:${i}})"><i class="k" style="font-size:3.6rem">${tm.n}</i><b>${esc(nm(tm))}<small>${tm.subjects.length} ${t('subjectsN')}</small></b></button>`).join('')+`</div>`;
 },
 subjects(){
  return `<h2 class="h k">${t('pickSubject')}</h2><div class="covers">`+
   Tm().subjects.map((s,i)=>`<button class="cover ${s.pdf||s.pdf_url?'':'off'}" style="--c:${colorOf(s.code)}" onclick="go('subject',{subject:${i}})"><span class="em">${emo(s.code)}</span><b>${esc(nm(s))}</b><span class="chips">${chip(s.pdf||s.pdf_url,'book')}${chip(s.solved||s.solved_url,'check')}${chip(true,'play')}${chip(s.pdf,'spark')}</span></button>`).join('')+`</div>`;
 },
 subject(){
  const s=Sub(),u=`/api/book/${encodeURIComponent(s.code)}/pdf`;
  const book=s.pdf?u:s.pdf_url, sol=s.solved?u+'?solved=1':s.solved_url;
  return `<div class="shero" style="--c:${colorOf(s.code)}"><span class="em">${emo(s.code)}</span><div><h2 class="k">${esc(nm(s))}</h2><p>${esc(nm(Y()))} · ${esc(nm(Tm()))}</p></div></div>`+
   (s.pdf?`<button class="row ai" onclick="go('ask')"><span class="ic">${ico('spark')}</span><span><b>${t('ask')}</b><small>${t('askHint')}</small></span><span class="ar">‹</span></button>`
         :rowOff('spark',t('ask'),t('notAvail')))+
   (book?rowA(book,'book',t('book'),t('bookHint')):rowOff('book',t('book'),t('soon')))+
   (sol?rowA(sol,'check',t('solved'),t('solvedHint')):rowOff('check',t('solved'),t('soon')))+
   rowBtn("go('lessons')",'play',t('videos'),t('videosHint'))+
   (ADMIN?`<p class="hint">books/${esc(s.code)}.pdf · books/${esc(s.code)}_solved.pdf</p>`:'');
 },
 lessons(){
  const s=Sub();
  return `<div class="shero" style="--c:${colorOf(s.code)}"><span class="em">${emo(s.code)}</span><div><h2 class="k">${esc(nm(s))}</h2><p>${esc(nm(Y()))} · ${esc(nm(Tm()))}</p></div></div>
   <div id="lessonsList"><p class="hint">${t('loadingLessons')}</p></div>`;
 },
 ask(){
  return `<h2 class="h k">${esc(nm(Sub()))}</h2>
   <div class="field"><label for="q">${t('qLabel')}</label><input class="inp" type="text" id="q" placeholder="${t('qPh')}" enterkeyhint="search" autocomplete="off" onkeydown="if(event.key==='Enter')doAsk()"></div>
   <button class="btn" id="go" onclick="doAsk()">${t('search')}</button><div id="out" aria-live="polite"></div>`;
 },
 custom(){
  return `<h2 class="h k">${t('customTitle')}</h2><p class="hint" style="margin-top:-6px">${t('customSub')}</p>
   <label class="drop">${ico('up')}<input type="file" id="f" onchange="pickFile(this.files[0])"><b>${t('dropT')}</b><small>${t('dropS')}</small></label>
   <div class="upst" id="upst">${upHTML()}</div>
   <div class="field"><label for="q">${t('qLabel')}</label><input class="inp" type="text" id="q" placeholder="${t('qPh')}" autocomplete="off" onkeydown="if(event.key==='Enter')doCustom()"></div>
   <button class="btn" id="go" onclick="doCustom()">${t('search')}</button><div id="out" aria-live="polite"></div>`;
 }
};

function upHTML(){
  const u=state.up;
  if(u.mode==='prog')return `<div class="prog"><i style="width:${u.pct}%"></i></div><p class="hint" style="margin:6px 2px 0">${t('uploading')} ${u.pct}% · ${esc(u.name)}</p>`;
  if(u.mode==='ok'&&state.custom)return `<div class="okchip"><span>✓ ${t('ready')} · ${state.custom.pages} ${t('pagesN')}</span><bdi>${esc(state.custom.name)}</bdi></div>`;
  if(u.mode==='err')return `<div class="errchip">${esc(u.msg)}</div>`;
  return '';
}
function setUp(p){state.up=p;const e=$('upst');if(e)e.innerHTML=upHTML()}
function pickFile(f){
  if(!f)return;
  state.custom=null;
  if(f.size>500*1024*1024){setUp({mode:'err',msg:t('tooBig')});return}
  const xhr=new XMLHttpRequest();xhr.open('POST','/api/custom/upload');
  xhr.upload.onprogress=e=>{if(e.lengthComputable)setUp({mode:'prog',pct:Math.round(e.loaded/e.total*100),name:f.name})};
  xhr.onload=()=>{let d={};try{d=JSON.parse(xhr.responseText)}catch(_){}
    if(xhr.status===200&&d.file_id){state.custom={id:d.file_id,name:f.name,pages:d.pages};setUp({mode:'ok'})}
    else setUp({mode:'err',msg:d.error_ar||d.error||t('errServer')})};
  xhr.onerror=()=>setUp({mode:'err',msg:t('errNet')});
  const fd=new FormData();fd.append('file',f);setUp({mode:'prog',pct:0,name:f.name});xhr.send(fd);
}

async function loadLessons(){
  const s=Sub();if(!s)return;
  const box=$('lessonsList');if(!box)return;
  if(state.lessonsCode===s.code&&state.lessons){filterLessons();return}
  try{
    const r=await fetch('/api/lessons?code='+encodeURIComponent(s.code));
    if(!r.ok)throw new Error('bad');
    state.lessons=await r.json();state.lessonsCode=s.code;
  }catch(e){const b=$('lessonsList');if(b)b.innerHTML=`<div class="err"><p>${t('lessonsErr')}</p></div>`;return}
  filterLessons();
}
function filterLessons(){
  const box=$('lessonsList');if(!box||!state.lessons)return;
  const all=state.lessons.lessons||[];
  box.innerHTML=all.length
    ? all.map(l=>rowA(l.url,'play',esc(l.title),t('videosHint'))).join('')
    : rowA(state.lessons.all_url||Sub().video,'play',t('allLessons'),t('videosHint'));
}
function render(){
  document.documentElement.lang=state.lang;document.documentElement.dir=state.lang==='ar'?'rtl':'ltr';document.body.dir=document.documentElement.dir;
  $('ttl').textContent=t('title');$('sub').textContent=t('sub');$('lang').textContent=state.lang==='ar'?'English':'عربي';$('zclose').textContent=t('close');
  const nb=(on,fn,ic,l)=>`<button class="${on?'on':''}" onclick="${fn}">${ico(ic)}<span>${l}</span></button>`;
  $('nav').innerHTML=nb(state.view!=='custom','go(\'home\')','home',t('home'))+nb(state.view==='custom','go(\'custom\')','up',t('upload'))+nb(false,'toggleLang()','globe',t('lang'));
  if(!state.cat){$('app').innerHTML='<div class="loading"><div class="sk"></div><div class="sk"></div><div class="sk"></div></div>';return}
  $('app').innerHTML=(state.view==='home'?'':crumbs())+views[state.view]();
  const cr=document.querySelector('.crumbs');if(cr)cr.scrollLeft=state.lang==='ar'?-cr.scrollWidth:cr.scrollWidth;
  if(state.view==='lessons')loadLessons();
}

document.addEventListener('click',e=>{
  const a=e.target.closest('a[href*="youtube.com"]');if(!a)return;
  if(!/iPhone|iPad|iPod|Android/i.test(navigator.userAgent))return;
  e.preventDefault();
  const u=new URL(a.href);
  const app='youtube://'+u.pathname.replace(/^\//,'')+u.search;
  const t0=Date.now();
  location.href=app;
  setTimeout(()=>{if(!document.hidden&&Date.now()-t0<2500)location.href=a.href},1400);
});
let timer=null,lastRun=null;
function loading(){
  const m=[t('l1'),t('l2'),t('l3')];let i=0;
  $('out').innerHTML=`<div class="loading"><p id="lm">${m[0]}</p><div class="sk"></div><div class="sk"></div><div class="sk"></div><div class="sk img"></div></div>`;
  clearInterval(timer);timer=setInterval(()=>{i=Math.min(i+1,m.length-1);const e=$('lm');if(e)e.textContent=m[i]},3000);
}
function showError(msg,retry,detail){
  $('out').innerHTML=`<div class="err"><p>${esc(msg)}</p>${detail?`<p dir="ltr" style="margin-top:8px;font-size:.75rem;opacity:.85;overflow-wrap:anywhere">${esc(detail)}</p>`:''}</div>`+(retry?`<button class="btn alt" onclick="lastRun()">${t('retry')}</button>`:'');
}
function renderAnswer(txt){
  // يعرض LaTeX بين $$...$$ (و$...$ داخل الجداول) بتنسيق رياضي كالكتاب: كسور فوق وتحت وأسس ورموز سفلية
  const parts=String(txt==null?'':txt).split(/(\$\$[\s\S]+?\$\$|\$[^$\n]+?\$)/g);
  return parts.map(part=>{
    const disp=part.startsWith('$$')&&part.endsWith('$$')&&part.length>4;
    const inl=!disp&&part.startsWith('$')&&part.endsWith('$')&&part.length>2;
    if(disp||inl){
      const tex=part.slice(disp?2:1,disp?-2:-1).trim();
      if(typeof window!=='undefined'&&window.katex){try{return `<span class="${disp?'math':'imath'}" dir="ltr">${katex.renderToString(tex,{displayMode:disp,throwOnError:false})}</span>`}catch(_){}}
      return `<span class="${disp?'math':'imath'}" dir="ltr">${esc(tex)}</span>`;
    }
    return esc(part);
  }).join('');
}
function showResult(d,o){
  o=o||{};
  const same=d.pdf_page===d.page_number;
  $('out').innerHTML=`<div class="res"><div class="rtop">${d.page_number?`<div class="med"><small>${t('page')}</small><b>${esc(d.page_number)}</b></div>`:''}${same||!d.pdf_page?'':`<span class="fp">${t('pdfPage')}: ${esc(d.pdf_page)}</span>`}</div>
   ${d.note?`<p class="note">${esc(d.note)}</p>`:''}
   ${d.detail?`<p dir="ltr" class="hint">${esc(d.detail)}</p>`:''}
   ${d.verified?`<p class="vchip">✓ ${t('verified')}</p>`:''}
   ${d.answer?`<div class="atext">${renderAnswer(d.answer)}</div>`:''}
   ${d.highlight?`<blockquote><small>${t('fromBook')}</small>${esc(d.highlight)}</blockquote>`:''}
   ${d.page_image?`<figure><img src="${d.page_image}" alt="" onclick="zoomImg(this.src)"><figcaption>${t('pageCap')}</figcaption></figure>`:''}</div>`;
  if(!o.noscroll)$('out').scrollIntoView({behavior:'smooth',block:'start'});
}
function zoomImg(src){$('zimg').src=src;$('zoom').classList.add('on')}
let runId=0,lastQA="";
async function runAsk(urlAsk){
  // لا نتيجة مؤقتة أبداً: مؤشر انتظار فقط، ثم الإجابة النهائية المتحقق منها مرة واحدة
  const my=++runId;lastRun=()=>runAsk(urlAsk);
  $('go').disabled=true;loading();
  const ctrl=new AbortController(),to=setTimeout(()=>ctrl.abort(),130000);
  try{
    const r=await fetch(urlAsk,{signal:ctrl.signal});const txt=await r.text();let d;
    try{d=JSON.parse(txt)}catch(_){d={error_ar:t('errServer')}}
    if(my!==runId)return;
    clearInterval(timer);
    if(r.ok){showResult(d);try{lastQA=("سؤال سابق: "+decodeURIComponent((urlAsk.split("query=")[1]||"").split("&")[0])+" | جواب سابق: "+(d.answer||"").slice(0,500)).slice(0,1100)}catch(_){}}
    else showError(d.error_ar||d.error||t('errServer'),d.retry!==false,d.detail);
  }catch(e){
    if(my!==runId)return;
    clearInterval(timer);
    showError(e.name==='AbortError'?t('errSlow'):t('errNet'),true);
  }finally{clearTimeout(to);if(my===runId){const b=$('go');if(b)b.disabled=false}}
}
function doAsk(){
  const q=$('q').value.trim();if(!q){$('q').focus();return}
  const c=encodeURIComponent(Sub().code),qq=encodeURIComponent(q);
  const hh=lastQA?`&history=${encodeURIComponent(lastQA)}`:"";
  runAsk(`/api/search?book_code=${c}&query=${qq}${hh}`);
}
function doCustom(){
  if(!state.custom){$('f').click();return}
  const q=$('q').value.trim();if(!q){$('q').focus();return}
  const id=state.custom.id,qq=encodeURIComponent(q);
  const hh=lastQA?`&history=${encodeURIComponent(lastQA)}`:"";
  runAsk(`/api/custom/ask?file_id=${id}&query=${qq}${hh}`);
}

(async function init(){
  render();
  try{const r=await fetch('/api/catalog');state.cat=await r.json();}
  catch(e){$('app').innerHTML=`<div class="err"><p>${t('errServer')}</p></div><button class="btn alt" onclick="location.reload()">${t('retry')}</button>`;return}
  history.replaceState({view:'home'},'');render();
})();
</script>
</body>
</html>
"""

ADMIN_PAGE = r"""<!DOCTYPE html>
<html lang="ar" dir="rtl"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>لوحة الإدارة</title>
<link href="https://fonts.googleapis.com/css2?family=IBM+Plex+Sans+Arabic:wght@400;600;700&family=Reem+Kufi:wght@700&display=swap" rel="stylesheet">
<style>
*{box-sizing:border-box}body{margin:0;background:#f3f1ea;color:#13211c;font-family:'IBM Plex Sans Arabic',sans-serif;line-height:1.7;padding:16px}
.w{max-width:680px;margin:0 auto}h1{font-family:'Reem Kufi',sans-serif;color:#0e5a44;margin:0 0 4px}
.card{background:#fff;border:1px solid #d9d4c4;border-radius:18px;padding:16px;margin:14px 0}
h2{margin:0 0 10px;font-size:1.05rem}label{display:block;font-weight:600;margin:10px 0 4px;font-size:.9rem}
select,input[type=text],input[type=password],textarea{width:100%;padding:11px;border:1.5px solid #b9b39c;border-radius:12px;font:inherit;background:#fff}
textarea{min-height:170px;direction:rtl;font-size:.9rem}
button{width:100%;margin-top:12px;padding:13px;border:0;border-radius:12px;background:#0e5a44;color:#f1e2b8;font:inherit;font-weight:700;cursor:pointer}
.bar{height:10px;background:#e4dfcf;border-radius:9px;overflow:hidden;margin-top:10px}.bar i{display:block;height:100%;width:0;background:#c8a04a}
.msg{margin-top:10px;font-size:.9rem}.ok{color:#0e5a44}.bad{color:#a2301f}.hint{color:#5d6b64;font-size:.82rem}
table{width:100%;border-collapse:collapse;font-size:.8rem}td,th{border-bottom:1px solid #e4dfcf;padding:4px 6px;text-align:start}
</style></head><body><div class="w">
<h1>لوحة الإدارة</h1><p class="hint">ارفع الكتب بدل وضعها يدوياً في المجلد. تحتاج المتغير ADMIN_KEY في Render.</p>
<div class="card"><label>مفتاح الإدارة</label><input type="password" id="key" placeholder="ADMIN_KEY"></div>

<div class="card"><h2>1) رفع كتاب واحد</h2>
<label>المرحلة</label><select id="st"></select><label>الصف</label><select id="yr"></select>
<label>الفصل</label><select id="tm"></select><label>المادة</label><select id="sb"></select>
<label>النوع</label><select id="kind"><option value="pdf">الكتاب (غير محلول)</option><option value="solved">الكتاب محلول</option></select>
<label>ملف PDF (حتى 500 ميجابايت)</label><input type="file" id="file" accept="application/pdf">
<button onclick="one()">رفع</button><div class="bar"><i id="b1"></i></div><div class="msg" id="m1"></div></div>

<div class="card"><h2>2) رفع جماعي</h2><p class="hint">سمِّ كل ملف باسم الكود: p3_t1_math.pdf أو p3_t1_math_solved.pdf (القائمة الكاملة: <a href="/api/missing" target="_blank">/api/missing</a>)</p>
<input type="file" id="bulk" accept="application/pdf" multiple><button onclick="bulk()">رفع الملفات</button><div class="bar"><i id="b2"></i></div><div class="msg" id="m2"></div></div>

<div class="card"><h2>3) ربط رابط خارجي (كتاب، محلول، أو فيديو)</h2>
<label>الكود (يتبع الاختيارات أعلاه)</label><input type="text" id="code" readonly>
<label>النوع</label><select id="lk"><option value="pdf">رابط الكتاب</option><option value="solved">رابط المحلول</option><option value="video">رابط شرح الكتاب (قائمة تشغيل أو فيديو)</option></select>
<label>الرابط (اتركه فارغاً للحذف)</label><input type="text" id="url" placeholder="https://..." dir="ltr">
<button onclick="link()">حفظ الرابط</button><div class="msg" id="m3"></div></div>

<div class="card"><h2>4) تعديل مواد الفصل المختار</h2>
<p class="hint">يتبع المرحلة والصف والفصل أعلاه. كل سطر: <b dir="ltr">slug|الاسم العربي|English</b> مثل <span dir="ltr">math|الرياضيات 2-2|Mathematics 2-2</span> (slug بالإنجليزية بدون شرطة سفلية). اتركه فارغاً للرجوع للقائمة الافتراضية. غيّر اسم الـ slug يغيّر اسم ملف الكتاب المطلوب.</p>
<textarea id="subs"></textarea>
<button onclick="saveSubs()">حفظ مواد هذا الفصل</button><div class="msg" id="m4"></div></div>

<div class="card"><h2>5) دروس المادة المختارة (شرح عين)</h2>
<p class="hint">يتبع المادة المختارة أعلاه. كل سطر اسم درس، واختيارياً بعده <b>|</b> ورابط شرحه. بدون رابط يحوّل الدرس تلقائياً لبحثه داخل قناة عين. اتركه فارغاً لحذف التعديل والرجوع للدروس الافتراضية أو فهرس الكتاب.</p>
<textarea id="lessons" placeholder="1-1 اسم الدرس الأول&#10;1-2 اسم الدرس الثاني"></textarea>
<button onclick="saveLessons()">حفظ دروس هذه المادة</button><div class="msg" id="m6"></div></div>

<div class="card"><h2>6) فحص الذكاء الاصطناعي</h2><p class="hint">يجرّب كل موديل ويعرض سبب الفشل (مفتاح خاطئ، اسم موديل غير صحيح، انتهاء الرصيد...).</p><button onclick="aiTest()">افحص الآن</button><div class="msg" id="m5"></div></div>
<div class="card"><h2>حالة الكتب</h2><div id="tbl" class="hint">...</div></div></div>
<script>
let cat;const $=i=>document.getElementById(i);
const key=()=>{const k=$('key').value;sessionStorage.setItem('ak',k);return k};
$('key').value=sessionStorage.getItem('ak')||'';
function fill(sel,arr,fn){sel.innerHTML=arr.map((x,i)=>`<option value="${i}">${fn(x)}</option>`).join('')}
function term(){const s=cat.stages[$('st').value],y=s.years[$('yr').value];return y.terms[$('tm').value]}
function cur(){return term().subjects[$('sb').value]}
function group(){const m=(term().subjects[0]||{code:''}).code.match(/^([a-z]\d_t\d)_/);return m?m[1]:('' + 'psm'[+$('st').value] + (+$('yr').value+1) + '_t' + (+$('tm').value+1))}
function onSt(){fill($('yr'),cat.stages[$('st').value].years,y=>y.ar);onYr()}
function onYr(){fill($('tm'),cat.stages[$('st').value].years[$('yr').value].terms,t=>t.ar);onTm()}
function onTm(){fill($('sb'),term().subjects,s=>s.ar);
 $('subs').value=term().subjects.map(s=>s.code.replace(/^[a-z]\d_t\d_/,'')+'|'+s.ar+'|'+s.en).join('\n');onSb()}
function onSb(){const s=cur();$('code').value=s?s.code:''}
function xhr(url,fd,bar,msg,done){const x=new XMLHttpRequest();x.open('POST',url);
 x.upload.onprogress=e=>{if(e.lengthComputable)$(bar).style.width=(e.loaded/e.total*100)+'%'};
 x.onload=()=>{let d={};try{d=JSON.parse(x.responseText)}catch(_){}
  if(x.status===200){$(msg).className='msg ok';$(msg).textContent=done(d);load()}else{$(msg).className='msg bad';$(msg).textContent=d.error_ar||d.error||'فشل الرفع'}};
 x.onerror=()=>{$(msg).className='msg bad';$(msg).textContent='انقطع الاتصال'};
 $(bar).style.width='0';$(msg).textContent='جاري الرفع...';x.send(fd)}
function one(){const f=$('file').files[0];if(!f)return;const fd=new FormData();fd.append('key',key());fd.append('code',cur().code);fd.append('kind',$('kind').value);fd.append('file',f);
 xhr('/api/admin/upload',fd,'b1','m1',()=>'تم رفع '+cur().code)}
function bulk(){const fs=$('bulk').files;if(!fs.length)return;const fd=new FormData();fd.append('key',key());for(const f of fs)fd.append('files',f);
 xhr('/api/admin/bulk',fd,'b2','m2',d=>{const ok=d.results.filter(r=>r.ok).length;const bad=d.results.filter(r=>!r.ok).map(r=>r.file+': '+r.error).join(' | ');return `تم رفع ${ok} من ${d.results.length}`+(bad?' — '+bad:'')})}
async function link(){const fd=new FormData();fd.append('key',key());fd.append('code',cur().code);fd.append('kind',$('lk').value);fd.append('url',$('url').value.trim());
 const r=await fetch('/api/admin/link',{method:'POST',body:fd});const d=await r.json();$('m3').className='msg '+(r.ok?'ok':'bad');$('m3').textContent=r.ok?'تم الحفظ':(d.error_ar||'فشل');load()}
async function saveSubs(){const fd=new FormData();fd.append('key',key());fd.append('group',group());fd.append('text',$('subs').value);
 const r=await fetch('/api/admin/catalog',{method:'POST',body:fd});const d=await r.json();$('m4').className='msg '+(r.ok?'ok':'bad');
 $('m4').textContent=r.ok?('تم الحفظ ('+d.count+' مادة)'):(d.error_ar||'فشل');if(r.ok)load(true)}
async function saveLessons(){const fd=new FormData();fd.append('key',key());fd.append('code',cur().code);fd.append('text',$('lessons').value);
 const r=await fetch('/api/admin/lessons',{method:'POST',body:fd});const d=await r.json();$('m6').className='msg '+(r.ok?'ok':'bad');
 $('m6').textContent=r.ok?('تم حفظ '+d.count+' درساً لمادة '+cur().ar):(d.error_ar||'فشل')}
async function aiTest(){const fd=new FormData();fd.append('key',key());$('m5').className='msg';$('m5').textContent='جاري الفحص...';
 const r=await fetch('/api/admin/ai-test',{method:'POST',body:fd});const d=await r.json();
 if(!r.ok){$('m5').className='msg bad';$('m5').textContent=d.error_ar||'فشل';return}
 let h=d.results.map(x=>`<div class="${x.ok?'ok':'bad'}" dir="ltr">${x.provider} / ${x.model}: ${x.ok?('OK ('+x.ms+' ms)'):('ERROR '+x.error)}</div>`).join('');
 if(!d.results.length)h='<div class="bad">لا يوجد أي مفتاح مضبوط (ANTHROPIC_API_KEY / GEMINI_API_KEY)</div>';
 $('m5').innerHTML=h}
async function load(keepText){cat=await (await fetch('/api/catalog')).json();
 const keep=[$('st').value,$('yr').value,$('tm').value,$('sb').value];
 fill($('st'),cat.stages,s=>s.ar);if(keep[0])$('st').value=keep[0];fill($('yr'),cat.stages[$('st').value].years,y=>y.ar);if(keep[1])$('yr').value=keep[1];
 fill($('tm'),cat.stages[$('st').value].years[$('yr').value].terms,t=>t.ar);if(keep[2])$('tm').value=keep[2];
 fill($('sb'),term().subjects,s=>s.ar);if(keep[3])$('sb').value=keep[3];onSb();
 if(!$('subs').value||keepText)$('subs').value=term().subjects.map(s=>s.code.replace(/^[a-z]\d_t\d_/,'')+'|'+s.ar+'|'+s.en).join('\n');
 let n=0,h=0,rows='';for(const s of cat.stages)for(const y of s.years)for(const t of y.terms)for(const b of t.subjects){n++;if(b.pdf)h++;if(b.pdf||b.solved)rows+=`<tr><td>${b.code}</td><td>${b.ar}</td><td>${b.pdf?'✓':''}</td><td>${b.solved?'✓':''}</td></tr>`}
 $('tbl').innerHTML=`<p>${h} من ${n} كتاب مرفوع</p>`+(rows?`<table><tr><th>الكود</th><th>المادة</th><th>كتاب</th><th>محلول</th></tr>${rows}</table>`:'')}
$('st').onchange=onSt;$('yr').onchange=onYr;$('tm').onchange=onTm;$('sb').onchange=onSb;load();
</script></body></html>
"""

import smart; smart.apply(globals())

if __name__ == "__main__":
    import uvicorn
    uvicorn.run("main:app", host="0.0.0.0", port=int(os.environ.get("PORT", "10000")))
