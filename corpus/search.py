"""Поиск по корпусу: разбор параметров формы и построение запросов к базе.
Лексико-грамматический поиск по цепочке слов + математические условия."""
import re

from django.core.cache import cache
from django.db.models import Exists, ExpressionWrapper, F, IntegerField, OuterRef, Q

from .models import MathAnnotation, Tag, Token
from .ud import FEATURE_ORDER, FEATURE_RU, pos_label, value_label

OPTIONS_KEY = "mathicon_search_options"
FEAT_KEY = re.compile(r"^[A-Za-z][A-Za-z0-9]*$")   # защита: имя признака попадает в запрос
MAX_WORDS = 5       # сколько слов можно задать в запросе
MAX_DIST = 20       # максимальное расстояние между словами


def lc(s):
    """Нижний регистр. Одна и та же функция при загрузке текстов и при поиске."""
    return (s or "").lower()


def _int(value, default):
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _variants(raw):
    return [v.strip() for v in (raw or "").split("|") if v.strip()]


def _text_q(field, raw, exact, lower=False):
    """Условие по текстовому полю. Варианты через |; «полное совпадение» или «содержит».
    Для регистронезависимого поиска ищем в полях *_lower."""
    q = Q()
    for v in _variants(raw):
        v = lc(v) if lower else v
        q |= Q(**{f"{field}__{'exact' if exact else 'contains'}": v})
    return q


class Block:
    """Одно слово запроса (блок «Слово N»)."""

    def __init__(self, get, i, submitted):
        pre = f"w{i}_"
        self.form = get.get(pre + "form", "").strip()
        self.lemma = get.get(pre + "lemma", "").strip()
        self.pos = get.get(pre + "pos", "").strip()
        self.exact = ((pre + "exact") in get) if submitted else True   # по умолчанию — полное
        fpre = pre + "f_"
        self.feats = {k[len(fpre):]: v for k, v in get.items()
                      if k.startswith(fpre) and v and FEAT_KEY.match(k[len(fpre):])}
        # расстояние до предыдущего слова (для слов 2, 3, ...): от dmin до dmax
        self.dmin = min(max(_int(get.get(f"d{i}_min"), 1), 1), MAX_DIST)
        self.dmax = min(max(_int(get.get(f"d{i}_max"), self.dmin), self.dmin), MAX_DIST)

    @property
    def has_cond(self):
        return bool(self.form or self.lemma or self.pos or self.feats)


class Params:
    """Параметры поиска из строки запроса (GET)."""

    def __init__(self, get):
        self.submitted = "go" in get
        s = self.submitted
        self.n = min(max(_int(get.get("n"), 1), 1), MAX_WORDS)
        self.blocks = [Block(get, i, s) for i in range(1, self.n + 1)]
        # математическая часть (учитывается, только если стоит галочка math)
        self.math = "math" in get
        self.mword = min(max(_int(get.get("mword"), 1), 1), self.n) - 1   # к какому слову (с 0)
        tag = get.get("tag", "")
        self.tag = int(tag) if tag.isdigit() else None
        self.sub = ("sub" in get) if (s and self.math) else True
        self.mname = get.get("mname", "").strip()
        self.msurface = get.get("msurface", "").strip()
        self.mexact = ("mexact" in get) if (s and self.math) else True

    @property
    def has_lex(self):
        return any(b.has_cond for b in self.blocks)

    @property
    def active(self):
        return self.has_lex or self.math


def block_q(b):
    q = (_text_q("form_lower", b.form, b.exact, lower=True)
         & _text_q("lemma_lower", b.lemma, b.exact, lower=True))
    if b.pos:
        q &= Q(pos=b.pos)
    for key, value in b.feats.items():
        q &= Q(**{f"morph__{key}": value})
    return q


def math_filter(p):
    q = Q()
    if p.tag:
        tag = Tag.objects.filter(pk=p.tag).first()
        ids = (tag.descendant_ids() if p.sub else {tag.pk}) if tag else []
        q &= Q(tag_id__in=ids)
    q &= _text_q("name", p.mname, p.mexact)                    # значение: регистр важен (n и N)
    q &= _text_q("surface_lower", p.msurface, p.mexact, lower=True)
    return q


def _block_qs(qs, p, k):
    """Условия k-го слова (нумерация с 0), без связи со следующими словами."""
    qs = qs.filter(block_q(p.blocks[k]))
    if p.math and p.mword == k:       # слово должно лежать внутри подходящей аннотации
        qs = qs.filter(Exists(MathAnnotation.objects.filter(
            math_filter(p), text_id=OuterRef("text_id"),
            begin__lte=OuterRef("begin"), end__gte=OuterRef("end"))))
    return qs


def _with_followers(qs, p, k):
    """Слова уровня k, за которыми в том же предложении идёт остальная цепочка слов."""
    qs = _block_qs(qs, p, k)
    if k + 1 < len(p.blocks):
        nxt_block = p.blocks[k + 1]
        nxt = (Token.objects.filter(sentence_id=OuterRef("sentence_id"))
               .annotate(gap=ExpressionWrapper(F("index") - OuterRef("index"),
                                               output_field=IntegerField()))
               .filter(gap__gte=nxt_block.dmin, gap__lte=nxt_block.dmax))
        qs = qs.filter(Exists(_with_followers(nxt, p, k + 1)))
    return qs


def run_search(p):
    """Возвращает (queryset, kind).
    Есть лексико-грамматические условия → результаты это начала цепочек слов (kind='token').
    Только математика → результаты это аннотации (kind='annotation')."""
    if p.has_lex:
        qs = _with_followers(Token.objects.all(), p, 0)
        return qs.select_related("text", "sentence").order_by("text_id", "index"), "token"
    qs = (MathAnnotation.objects.filter(math_filter(p))
          .select_related("text", "tag", "first_token__sentence"))
    return qs.order_by("text_id", "begin"), "annotation"


def find_chain(p, first):
    """По найденному первому слову собирает всю цепочку (для подсветки в результатах)."""
    def go(prev, k):
        if k >= len(p.blocks):
            return []
        b = p.blocks[k]
        cands = (Token.objects.filter(sentence_id=prev.sentence_id,
                                      index__gte=prev.index + b.dmin,
                                      index__lte=prev.index + b.dmax).order_by("index"))
        for cand in _block_qs(cands, p, k):
            rest = go(cand, k + 1)
            if rest is not None:
                return [cand] + rest
        return None

    rest = go(first, 1)
    return [first] + (rest or [])


def search_options():
    """Значения для выпадающих списков берём из самой базы (кэш на 10 минут)."""
    data = cache.get(OPTIONS_KEY)
    if data is not None:
        return data
    pos = {v for v in Token.objects.order_by().values_list("pos", flat=True).distinct() if v}
    feats = {}
    for ms in Token.objects.order_by().values_list("morph_str", flat=True).distinct():
        for pair in (ms or "").split("|"):
            if "=" in pair:
                k, v = pair.split("=", 1)
                if FEAT_KEY.match(k):
                    feats.setdefault(k, set()).add(v)
    ordered = ([k for k in FEATURE_ORDER if k in feats]
               + sorted(k for k in feats if k not in FEATURE_ORDER))
    data = dict(
        pos=[dict(value=v, label=pos_label(v)) for v in sorted(pos)],
        feats=[dict(key=k, label=FEATURE_RU.get(k, k),
                    values=[dict(value=v, label=value_label(k, v)) for v in sorted(feats[k])])
               for k in ordered],
    )
    cache.set(OPTIONS_KEY, data, 600)
    return data