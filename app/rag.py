"""Asistente de políticas basado en RAG (solo asesor; no ejecuta decisiones)."""
from __future__ import annotations

import math
import os
import re
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Callable, Literal

import httpx
from pydantic import BaseModel, ConfigDict, StringConstraints

DEFAULT_POLICIES_DIR = Path(__file__).resolve().parent / "policies"

NO_SUPPORT_MESSAGE = (
    "No encontré respaldo en las políticas documentadas para responder esa consulta. "
    "Podés reformularla sobre alcance de compras, niveles de aprobación, requisitos de proveedores, "
    "homologación, plazos o emisión de órdenes."
)

ADVISORY_NOTE = (
    "Nota: esta respuesta es únicamente orientativa y se basa en las políticas citadas; "
    "las reglas deterministas del orquestador son las que deciden cada transición."
)

STOPWORDS = {
    "a", "al", "algo", "algun", "alguna", "algunos", "ante", "aun", "bajo", "cada",
    "como", "con", "contra", "cual", "cuales", "cuando", "de", "debe", "deben", "del", "desde", "donde",
    "el", "ella", "ellas", "ellos", "en", "entre", "era", "es", "esa", "esas", "ese",
    "esos", "esta", "estaba", "estan", "estas", "este", "estos", "fue", "ha", "hacia",
    "hasta", "hay", "la", "las", "le", "les", "lo", "los", "mas", "me", "mi", "mis",
    "mismo", "muy", "ni", "no", "nos", "o", "otra", "otras", "otro", "otros", "para",
    "pero", "por", "porque", "puede", "pueden", "que", "quien", "quienes", "se", "sea", "según", "segun",
    "ser", "si", "sin", "sobre", "solo", "son", "su", "sus", "tambien", "tan", "te",
    "tiene", "tienen", "toda", "todas", "todo", "todos", "tu", "tus", "un", "una",
    "unas", "uno", "unos", "y", "ya",
}

GENERIC_QUERY_TERMS = {
    "politic", "compr", "regl", "norm", "document", "pued", "deb", "tien",
    "hac", "cas", "solicitud", "cual", "quien", "como", "requier", "necesit",
    "aplic", "correspond", "permit", "dice", "indic", "usd", "dolar", "dolares",
    "corporativ", "corporativa", "corporativo", "estandar", "empresa", "empresarial",
}

STEM_RULES = (
    (r"^aprob\w*$", "aprob"),
    (r"^aprobar\w*$", "aprob"),
    (r"^aprueb\w*$", "aprob"),
    (r"^autoaprob\w*$", "autoaprob"),
    (r"^proveedor\w*$", "proveedor"),
    (r"^homolog\w*$", "homolog"),
    (r"^notebook\w*$", "notebook"),
    (r"^orden\w*$", "orden"),
    (r"^plaz\w*$", "plaz"),
    (r"^presupuest\w*$", "presupuest"),
    (r"^exclu\w*$", "exclu"),
    (r"^rechaz\w*$", "rechaz"),
    (r"^document\w*$", "document"),
    (r"^compr\w*$", "compr"),
    (r"^corporativ\w*$", "corporativ"),
    (r"^politic\w*$", "politic"),
    (r"^cotiz\w*$", "cotiz"),
    (r"^ofert\w*$", "ofert"),
    (r"^entreg\w*$", "entreg"),
    (r"^pag\w*$", "pag"),
    (r"^fisc\w*$", "fisc"),
    (r"^banc\w*$", "banc"),
    (r"^integridad\w*$", "integridad"),
    (r"^cumpl\w*$", "cumpl"),
    (r"^gerent\w*$", "gerent"),
    (r"^lider\w*$", "lider"),
    (r"^comit\w*$", "comit"),
    (r"^auditor\w*$", "auditor"),
    (r"^motiv\w*$", "motiv"),
    (r"^recib\w*$", "recib"),
    (r"^emit\w*$", "emit"),
    (r"^emision\w*$", "emit"),
    (r"^idempotent\w*$", "idempotent"),
    (r"^requer\w*$", "requer"),
    (r"^requisit\w*$", "requer"),
    (r"^requisicion\w*$", "solicitud"),
    (r"^solicitud\w*$", "solicitud"),
    (r"^menor\w*$", "menor"),
    (r"^median\w*$", "median"),
    (r"^mayor\w*$", "mayor"),
    (r"^dolar\w*$", "dolar"),
    (r"^viatic\w*$", "viatic"),
    (r"^viaj\w*$", "viaj"),
    (r"^avion\w*$", "avion"),
    (r"^cripto\w*$", "cripto"),
)

_COMPILED_STEMS = [(re.compile(pat), repl) for pat, repl in STEM_RULES]

_AMOUNT_PATTERNS = (
    re.compile(r"\busd\s*([0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+)\b", re.I),
    re.compile(r"\$\s*([0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+)\b"),
    re.compile(r"\b([0-9]{1,3}(?:\.[0-9]{3})+|[0-9]+)\s*(?:usd|d[oó]lares)\b", re.I),
)


class PolicyQuestionBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=3, max_length=500)]


class Citation(BaseModel):
    document: str
    title: str
    section: str
    excerpt: str
    score: float


class PolicyAnswer(BaseModel):
    question: str
    answer: str
    grounded: bool
    advisory_only: Literal[True] = True
    mode: Literal["local_extractive", "llm"]
    citations: list[Citation]


@dataclass(frozen=True)
class PolicyChunk:
    document: str
    title: str
    section: str
    text: str
    tokens: tuple[str, ...]
    token_set: frozenset[str]
    min_usd: int | None = None
    max_usd: int | None = None


def _strip_accents(text: str) -> str:
    decomposed = unicodedata.normalize("NFKD", text)
    return "".join(ch for ch in decomposed if not unicodedata.combining(ch))


def _stem(token: str) -> str:
    for regex, repl in _COMPILED_STEMS:
        if regex.match(token):
            return repl
    if len(token) > 5 and token.endswith("es"):
        return token[:-2]
    if len(token) > 4 and token.endswith("s"):
        return token[:-1]
    return token


def tokenize(text: str) -> list[str]:
    clean = _strip_accents(text.casefold())
    raw_tokens = re.findall(r"[a-z]+", clean)
    return [_stem(tok) for tok in raw_tokens if len(tok) > 1 and tok not in STOPWORDS]


def _parse_usd_number(raw: str) -> int:
    return int(raw.replace(".", ""))


def extract_usd_amounts(text: str) -> list[int]:
    amounts: list[int] = []
    for pattern in _AMOUNT_PATTERNS:
        for match in pattern.finditer(text):
            val = _parse_usd_number(match.group(1))
            if val > 0 and val not in amounts:
                amounts.append(val)
    return amounts


def _detect_amount_band(heading: str, body: str) -> tuple[int | None, int | None]:
    sample = f"{heading}\n{body}"
    m_range = re.search(
        r"(?:de|entre)\s+USD\s*([0-9.]+)\s*(?:a|y)\s+USD\s*([0-9.]+)", sample, re.I
    )
    if m_range:
        return _parse_usd_number(m_range.group(1)), _parse_usd_number(m_range.group(2))
    m_up_to = re.search(r"hasta\s+USD\s*([0-9.]+)", heading, re.I)
    if m_up_to:
        return 0, _parse_usd_number(m_up_to.group(1))
    m_more = re.search(r"m[aá]s\s+de\s+USD\s*([0-9.]+)", heading, re.I)
    if m_more:
        return _parse_usd_number(m_more.group(1)) + 1, None
    return None, None


def load_policy_chunks(policies_dir: Path | None = None) -> list[PolicyChunk]:
    directory = Path(policies_dir or DEFAULT_POLICIES_DIR)
    if not directory.is_dir():
        return []
    chunks: list[PolicyChunk] = []
    for path in sorted(directory.glob("*.md")):
        content = path.read_text(encoding="utf-8")
        title_match = re.search(r"^#\s+(.+)$", content, re.M)
        title = title_match.group(1).strip() if title_match else path.stem
        parts = re.split(r"(?m)^##\s+", content)
        for part in parts[1:]:
            lines = part.splitlines()
            if not lines:
                continue
            section = lines[0].strip()
            body = "\n".join(lines[1:]).strip()
            if not body:
                continue
            min_usd, max_usd = _detect_amount_band(section, body)
            # Repetir el encabezado aumenta el peso de términos clave de sección en BM25.
            indexed_text = f"{title} {section} {section} {body}"
            tokens = tuple(tokenize(indexed_text))
            chunks.append(
                PolicyChunk(
                    document=path.name,
                    title=title,
                    section=section,
                    text=body,
                    tokens=tokens,
                    token_set=frozenset(tokens),
                    min_usd=min_usd,
                    max_usd=max_usd,
                )
            )
    return chunks


def _band_matches(chunk: PolicyChunk, amounts: list[int]) -> bool:
    if not amounts or chunk.min_usd is None:
        return False
    for amount in amounts:
        lower_ok = amount >= chunk.min_usd
        upper_ok = chunk.max_usd is None or amount <= chunk.max_usd
        if lower_ok and upper_ok:
            return True
    return False


class PolicyRetriever:
    def __init__(self, chunks: list[PolicyChunk], *, k1: float = 1.4, b: float = 0.75):
        self.chunks = chunks
        self.k1 = k1
        self.b = b
        self.n_docs = len(chunks)
        self.avg_dl = (sum(len(c.tokens) for c in chunks) / self.n_docs) if self.n_docs else 1.0
        self.doc_freq: dict[str, int] = {}
        self.term_freqs: list[dict[str, int]] = []
        for chunk in chunks:
            tf: dict[str, int] = {}
            for tok in chunk.tokens:
                tf[tok] = tf.get(tok, 0) + 1
            self.term_freqs.append(tf)
            for tok in tf:
                self.doc_freq[tok] = self.doc_freq.get(tok, 0) + 1
        self.vocabulary = frozenset(self.doc_freq.keys())

    def documents_summary(self) -> list[dict]:
        grouped: dict[str, dict] = {}
        for chunk in self.chunks:
            entry = grouped.setdefault(
                chunk.document,
                {"document": chunk.document, "title": chunk.title, "sections": []},
            )
            entry["sections"].append(chunk.section)
        return list(grouped.values())

    def _idf(self, token: str) -> float:
        df = self.doc_freq.get(token, 0)
        return math.log(1.0 + (self.n_docs - df + 0.5) / (df + 0.5))

    def _bm25(self, idx: int, query_tokens: list[str]) -> float:
        tf = self.term_freqs[idx]
        dl = len(self.chunks[idx].tokens) or 1
        score = 0.0
        for tok in query_tokens:
            freq = tf.get(tok, 0)
            if freq == 0:
                continue
            idf = self._idf(tok)
            denom = freq + self.k1 * (1.0 - self.b + self.b * (dl / self.avg_dl))
            score += idf * (freq * (self.k1 + 1.0)) / denom
        return score

    def retrieve(self, question: str, *, top_k: int = 3, min_score: float = 1.6) -> list[tuple[PolicyChunk, float]]:
        if not self.chunks:
            return []
        tokens = tokenize(question)
        unique_tokens = list(dict.fromkeys(tokens))
        distinctive_terms = [t for t in unique_tokens if t not in GENERIC_QUERY_TERMS]
        amounts = extract_usd_amounts(question)

        # Si no hay términos distintivos ni montos conocidos, no inventar respaldo.
        known_distinctive = [t for t in distinctive_terms if t in self.vocabulary]
        if not known_distinctive and not (amounts and "aprob" in unique_tokens):
            return []
        # Si la mayoría de los términos distintivos de la pregunta son ajenos al corpus
        # (y tampoco hay coincidencia fuerte de banda monetaria), consideramos sin respaldo.
        if distinctive_terms:
            coverage = len(known_distinctive) / len(distinctive_terms)
            if coverage < 0.6 and not (amounts and any(_band_matches(c, amounts) for c in self.chunks)):
                return []

        scored: list[tuple[PolicyChunk, float, set[str], bool]] = []
        for idx, chunk in enumerate(self.chunks):
            matched_distinctive = {t for t in known_distinctive if t in chunk.token_set}
            band_hit = _band_matches(chunk, amounts)
            if not matched_distinctive and not band_hit:
                continue
            bm25 = self._bm25(idx, unique_tokens)
            # Evitar que una banda monetaria se cuele si la pregunta ni siquiera pide aprobación/matriz.
            if band_hit and ("aprob" in unique_tokens or "matriz" in unique_tokens or "quien" in _strip_accents(question.casefold())):
                bm25 += 4.5
            elif band_hit:
                bm25 += 1.5
            if bm25 >= min_score:
                scored.append((chunk, bm25, matched_distinctive, band_hit))

        if not scored:
            return []

        scored.sort(key=lambda item: item[1], reverse=True)

        # Selección greedy: priorizar el mejor chunk y sumar luego otros que aporten
        # términos distintivos aún no cubiertos (permite combinar dos documentos).
        selected: list[tuple[PolicyChunk, float]] = []
        covered_terms: set[str] = set()
        remaining = list(scored)

        first = remaining.pop(0)
        selected.append((first[0], round(first[1], 3)))
        covered_terms.update(first[2])

        while len(selected) < top_k and remaining:
            best_idx = -1
            best_gain = -1.0
            for i, (chunk, score, matched, band_hit) in enumerate(remaining):
                new_terms = matched - covered_terms
                if not new_terms:
                    continue
                doc_bonus = 0.8 if all(c.document != chunk.document for c, _ in selected) else 0.0
                # Si la pregunta contiene negación "no homologado", favorecer secciones de homologación/exclusión.
                gain = score + len(new_terms) * 1.2 + doc_bonus
                if gain > best_gain:
                    best_gain = gain
                    best_idx = i
            if best_idx < 0:
                break
            chosen = remaining.pop(best_idx)
            # No incluir un segundo fragmento marginal si apenas aporta señal.
            if chosen[1] < max(min_score, first[1] * 0.35):
                continue
            selected.append((chosen[0], round(chosen[1], 3)))
            covered_terms.update(chosen[2])

        return selected


def _build_extractive_answer(hits: list[tuple[PolicyChunk, float]]) -> str:
    lines = ["Según las políticas documentadas:"]
    for chunk, _ in hits:
        lines.append(f"- {chunk.text} [{chunk.title} — {chunk.section}]")
    lines.append(ADVISORY_NOTE)
    return "\n".join(lines)


def _call_openai_compatible_llm(question: str, citations: list[Citation]) -> str:
    url = os.environ["POLICY_LLM_API_URL"]
    api_key = os.environ["POLICY_LLM_API_KEY"]
    model = os.environ["POLICY_LLM_MODEL"]
    context = "\n\n".join(
        f"[{c.title} — {c.section}] ({c.document})\n{c.excerpt}" for c in citations
    )
    payload = {
        "model": model,
        "temperature": 0,
        "messages": [
            {
                "role": "system",
                "content": (
                    "Sos un asistente de políticas de compras. Respondé únicamente con base en el "
                    "contexto provisto y citá cada afirmación como [Título — Sección]. Si el contexto "
                    "no alcanza para responder, decí exactamente que no encontraste respaldo."
                ),
            },
            {
                "role": "user",
                "content": f"Contexto:\n{context}\n\nPregunta: {question}",
            },
        ],
    }
    response = httpx.post(
        url,
        headers={"Authorization": f"Bearer {api_key}"},
        json=payload,
        timeout=httpx.Timeout(20.0, connect=5.0),
    )
    response.raise_for_status()
    data = response.json()
    return str(data["choices"][0]["message"]["content"]).strip()


class PolicyAssistant:
    def __init__(
        self,
        policies_dir: Path | None = None,
        *,
        generator: Callable[[str, list[Citation]], str] | None = None,
    ):
        self.retriever = PolicyRetriever(load_policy_chunks(policies_dir))
        self.generator = generator

    def documents(self) -> list[dict]:
        return self.retriever.documents_summary()

    def _has_env_llm(self) -> bool:
        return all(
            os.getenv(name)
            for name in ("POLICY_LLM_API_URL", "POLICY_LLM_API_KEY", "POLICY_LLM_MODEL")
        )

    def ask(self, question: str) -> PolicyAnswer:
        hits = self.retriever.retrieve(question)
        if not hits:
            return PolicyAnswer(
                question=question,
                answer=NO_SUPPORT_MESSAGE,
                grounded=False,
                advisory_only=True,
                mode="local_extractive",
                citations=[],
            )
        citations = [
            Citation(
                document=chunk.document,
                title=chunk.title,
                section=chunk.section,
                excerpt=chunk.text,
                score=score,
            )
            for chunk, score in hits
        ]
        if self.generator is not None:
            answer = self.generator(question, citations)
            mode: Literal["local_extractive", "llm"] = "llm"
        elif self._has_env_llm():
            try:
                answer = _call_openai_compatible_llm(question, citations)
                mode = "llm"
            except (httpx.HTTPError, KeyError, IndexError, ValueError):
                answer = _build_extractive_answer(hits)
                mode = "local_extractive"
        else:
            answer = _build_extractive_answer(hits)
            mode = "local_extractive"
        return PolicyAnswer(
            question=question,
            answer=answer,
            grounded=True,
            advisory_only=True,
            mode=mode,
            citations=citations,
        )
