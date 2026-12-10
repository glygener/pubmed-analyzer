"""Fill department, institution, city, state and country for PubMed authors, in batches.

Each affiliation comes from the ROR ID in <AffiliationInfo>, the ROR ID OpenAlex gave a
matching string, ROR's affiliation matching and the string itself. NER runs once per batch,
on the strings still missing a field. Authors whose PubMed affiliations come to nothing get
their OpenAlex ones. ROR_CLIENT_ID and OPENALEX_API_KEY are sent when set; nothing needs
to be configured.
"""

import os
import re
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from itertools import batched

import pycountry
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from data_normalization.models import COUNTRIES

STATE_COUNTRIES = {"US", "CA", "AU", "IN", "BR", "MX"}  # `state` is None elsewhere
ROR_API = "https://api.ror.org/v2/organizations"
OPENALEX_API = "https://api.openalex.org/works"
WORKERS = 4  # ROR requests at a time
# Share of a string's words an OpenAlex string needs to lend its ROR ID.
HINT_OVERLAP = 0.8

_retry = Retry(total=5, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
_ror, _openalex = requests.Session(), requests.Session()
for _session in (_ror, _openalex):
    _session.mount("https://", HTTPAdapter(max_retries=_retry))
if key := os.environ.get("ROR_CLIENT_ID"):
    _ror.headers["Client-Id"] = key
if key := os.environ.get("OPENALEX_API_KEY"):
    _openalex.headers["Authorization"] = f"Bearer {key}"
_guesses: dict[str, dict] = {}  # NER results for the strings seen so far in this run


def _get(session: requests.Session, url: str, **params) -> dict | None:
    resp = session.get(url, params=params, timeout=30)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


def text_of(element) -> str | None:
    """All of an element's text, inline markup included, whitespace collapsed."""
    if element is None:
        return None
    return " ".join("".join(element.itertext()).split()) or None


# --- strings and countries --------------------------------------------------------------


def _clean(text: str | None) -> str | None:
    """Drop emails, 'none' placeholders, footnote marks, lead-ins and a dangling 'and'."""
    email = r"\s*(?:(?:electronic address|e-?mail(?: address)?)\s*:?\s*)?\S+@\S+"
    text = re.sub(email, "", text or "", flags=re.I)
    text = re.sub(r",\s*(?:none|n/a)\.?(?=\s*(?:,|$))", "", text, flags=re.I)
    text = " ".join(text.split())
    # "Joseph Zaia is at Boston University, ..."; "... M. Kane and L. Joshi are with ..."
    text = re.sub(r"^.{0,150}?\b(?:is|are) (?:at|with) ", "", text)
    text = re.sub(r"\.\s+[^;]{0,150}?\b(?:is|are) (?:at|with) ", "; ", text)
    # "‡Dept", "From the Dept", "1] Dept", "2Dept", "Authors' Affiliations: Dept"
    lead_in = (
        r"^(?:[^\w(\"'«]+|\d{1,2}(?:[\].]\s*|\s+|(?=[A-Z][a-z]))|[a-z]\s+(?=[A-Z])"
        r"|(?:From\s+)?the\s+|From\s+|and\s+|Authors?['’]?\s+Affiliations?:\s*"
        r"|Contribution\s+from\s+)+"
    )
    text = re.sub(lead_in, "", text)
    text = re.sub(r"(?:[\s,;]+and)+$", "", text.strip(" .;,"))  # "..., Japan, and"
    return text.strip(" .;,") or None


def _split_affiliations(text: str | None) -> list[str | None]:
    """'Dept A, Univ B, City, Country; Dept C, Univ D, City, Country' -> one string per
    affiliation, when every part has three or more comma-separated pieces."""
    parts = (text or "").split(";")
    return parts if len(parts) > 1 and all(p.count(",") >= 2 for p in parts) else [text]


def _ascii(text: str | None) -> str:
    """'Søren Müller' -> 'soren muller', for comparing names."""
    text = unicodedata.normalize("NFKD", text or "")
    return text.encode("ascii", "ignore").decode().casefold()


def _tokens(text: str | None) -> set[str]:
    return set(re.findall(r"[a-z]+", _ascii(text)))


def _words(name: str | None) -> set[str]:
    """A name's words over 3 letters, or all of them for names like 'MIT'."""
    tokens = _tokens(name)
    return {t for t in tokens if len(t) > 3} or tokens


@lru_cache(maxsize=10_000)
def _country_of(piece: str) -> str | None:
    """ISO2 code if the piece is just a country: a name, or a code in capitals ('USA')."""
    piece = piece.strip(" .;")
    mapped = COUNTRIES.get(piece.casefold())
    # Not "and" (Andorra's code), nor "Mar" (Morocco's) in "Instituto de Ciencias del Mar"
    code_like = len(piece) == 3 and piece.isupper()
    try:
        if piece[:1].isupper() and (mapped or len(piece) > 3 or code_like):
            return pycountry.countries.lookup(mapped or piece).alpha_2
    except LookupError:
        pass
    return None


_US = pycountry.subdivisions.get(country_code="US")
_US_STATES = {s.name.casefold() for s in _US} | {s.code[3:] for s in _US}


def _stated_country(text: str) -> str | None:
    """ISO2 code of the country the string ends with ('..., MD 20894, USA' -> 'US'); a US
    state counts as the US ('Boston, MA' isn't Morocco)."""
    words = [w for w in text.rsplit(",", 1)[-1].split() if not re.search(r"\d", w)]
    for i in range(len(words)):
        candidate = " ".join(words[i:]).strip(" .;")
        if candidate in _US_STATES or candidate.casefold() in _US_STATES:
            return "US"
        if code := _country_of(candidate):
            return code
    return None


# --- ROR --------------------------------------------------------------------------------


@lru_cache(maxsize=100_000)
def ror_record(ror_id: str) -> dict | None:
    """ROR record for a ROR ID or its URL."""
    return _get(_ror, f"{ROR_API}/{ror_id.rstrip('/').rsplit('/', 1)[-1]}")


@lru_cache(maxsize=200_000)
def ror_match(text: str) -> tuple[dict | None, str | None]:
    """ROR's chosen match for a free-text affiliation, and the substring it matched on."""
    items = (_get(_ror, ROR_API, affiliation=text) or {}).get("items", [])
    match = next((i for i in items if i.get("chosen")), {})
    return match.get("organization"), match.get("substring")


def _geo(org: dict | None) -> dict:
    return org["locations"][0]["geonames_details"] if org and org["locations"] else {}


def _same_country(org: dict | None, code: str | None) -> dict | None:
    """Drop a match in another country than the string's ("Hong Kong, China" is China)."""
    china = {"HK": "CN", "MO": "CN", "TW": "CN"}
    found = _geo(org).get("country_code")
    same = china.get(found, found) == china.get(code, code)
    return org if not (org and code) or same else None


def _locate(text: str, org: dict, substring: str | None) -> tuple[int, int] | None:
    """Where the string names the institution, its parent or ROR's substring; else the
    comma-separated piece sharing most words with one of its names, acronyms included
    ('The George Washington School of Medicine' for 'George Washington University')."""
    names = [n["value"] for n in org["names"] if "acronym" not in n["types"]]
    parents = [r["label"] for r in org["relationships"] if r["type"] == "parent"]
    lowered = text.casefold()
    for candidates in (names, parents, [substring] if substring != text else []):
        found = [
            (start, start + len(n))
            for n in candidates
            if n and (start := lowered.find(n.casefold())) >= 0
        ]
        if found:
            return min(found, key=lambda span: (span[0], -span[1]))
    best, span = 0.6, None
    for piece in re.finditer(r"[^,;]+", text):
        for name in [n["value"] for n in org["names"]] + parents:
            wanted = _words(name)
            share = len(wanted & _tokens(piece.group())) / len(wanted) if wanted else 0
            if share > best:
                best, span = share, piece.span()
    return span


# A piece after the institution's name that looks like one of its units: left to NER.
_UNIT = re.compile(
    r"\b(?:dep(?:artmen)?ts?|division|section|school|faculty|college|institute|labs?"
    r"|laborator(?:y|ies)|cent(?:er|re)s?|units?|programs?|graduate|clinic|service|group"
    r"|core|facility)\b",
    re.I,
)


def _department(text: str, org: dict, substring: str | None, guess=None) -> str | None:
    """Units named with the institution: before it ('Dept X, Univ Y, Athens, GA'), or after
    it when there's no address and one piece is left once places are dropped ('Univ Y,
    Dept X'). "" when there are none, None when NER may find one."""
    if (span := _locate(text, org, substring)) is None:
        return None
    head = text[: span[0]]
    before = re.sub(r"[\s,;]*(\bthe)?\s*$", "", head, flags=re.I)
    if before and not re.search(r"[,;]\s*(?:the\s+)?$", head, flags=re.I):
        # The name starts mid-piece.
        cut = max(before.rfind(","), before.rfind(";"))
        earlier = before[: max(cut, 0)].rstrip(" ,;")
        partial = before[cut + 1 :].strip()
        joiner = r"(?:\s+(?:and|at|of|to|in|for|from)|\s*[-–&/])+$"
        # A unit of its own ("Britton Chance Center at <...>"), or part of the name
        # ("Shemyakin-Ovchinnikov <Institute of ...>").
        if re.search(joiner, partial):
            before = earlier or re.sub(joiner, "", partial)
        elif len(partial.split()) <= 2:
            before = earlier
    # A country inside means affiliations run together; keep the units after it.
    for piece in reversed(list(re.finditer(r"[^,;]+", before))):
        country, _, rest = piece.group().partition(" and ")
        if _country_of(country):
            before = (rest + before[piece.end() :]).strip(" ,;")
            break
    # Drop pieces that only repeat the institution's own name.
    own = [n["value"] for n in org["names"] if "acronym" not in n["types"]]
    own = set().union(*map(_words, own))
    pieces = [p.strip() for p in re.split(r"[,;]", before)]
    if any(p and _words(p) <= own for p in pieces):
        before = ", ".join(p for p in pieces if p and not _words(p) <= own)
    if before:
        return before
    if _stated_country(text) or re.search(r"\d", text):
        # An address follows the name: only a unit-like piece right after it may be one.
        return None if _UNIT.search(text[span[1] :]) else ""
    # No address: drop the institution's own city/state and places NER tagged.
    geo, guess = _geo(org), guess or {}
    places = [geo.get("name"), geo.get("country_subdivision_name")]
    places = {
        (p or "").casefold() for p in places + [guess.get("city"), guess.get("state")]
    }
    rest = re.sub(r"^\s*\([^)]*\)", "", text[span[1] :])  # "<Name> (BNLMS)"
    after = [
        re.sub(r"^(?:and|the)\s+", "", s.strip(" .")) for s in re.split(r"[,;]", rest)
    ]
    kept = [
        s for s in after if s and s.casefold() not in places and not _stated_country(s)
    ]
    return "" if not kept else kept[0] if len(kept) == 1 else None


def _widen(text: str, fragment: str | None, institution: str | None) -> str | None:
    """NER often tags part of a unit ('Chemistry' of 'Institute of Chemistry'): use the
    whole piece, unless it names the institution. None for part of the institution."""
    inst = (institution or "").casefold()
    if not fragment or inst and fragment.casefold() in inst:
        return None
    pieces = [p for p in re.split(r"[,;]", text) if fragment.casefold() in p.casefold()]
    if not pieces or inst and inst in pieces[0].casefold():
        return fragment
    return _clean(pieces[0])


# --- one affiliation --------------------------------------------------------------------

# Not matched in ROR: "Department of Biological Sciences" got an institute in Moscow.
_BARE_UNIT = re.compile(
    r"(?:departments?|dept\b|divisions?|sections?|laborator(?:y|ies)|units?|programs?"
    r"|groups?|teams?)\b[^,;]*$",
    re.I,
)


@lru_cache(maxsize=200_000)
def _match(text: str | None, ids: tuple, hint: str | None) -> tuple:
    """(cleaned text, ROR record, ROR's substring, how it was found): all but NER."""
    text = _clean(text)
    stated = _stated_country(text) if text else None
    try:
        if org := next(filter(None, map(ror_record, ids)), None):
            return text, org, None, "identifier"
        if text and hint and (org := _same_country(ror_record(hint), stated)):
            return text, org, None, "openalex"
        if text and not (stated is None and _BARE_UNIT.match(text)):
            org, substring = ror_match(text)
            if org := _same_country(org, stated):
                return text, org, substring, "ror"
    except requests.RequestException:  # ROR unreachable even after retries: NER alone
        pass
    return text, None, None, None


def _needs_ner(text: str | None, org: dict | None, substring: str | None) -> bool:
    """Whether a field the ROR record leaves open could come from NER."""
    if not (text and org):
        return bool(text)
    geo = _geo(org)
    state = geo.get("country_subdivision_name")
    state = state or geo.get("country_code") not in STATE_COUNTRIES
    has_department = _department(text, org, substring) is not None
    return not (geo.get("name") and state and has_department)


def _fields(text, org, substring, matched_by, guess: dict) -> dict:
    """An affiliation's fields from its ROR record, filled in from NER's guess."""
    geo = _geo(org)
    names = org["names"] if org else []
    institution = next((n["value"] for n in names if "ror_display" in n["types"]), None)
    institution = institution or guess.get("institution")
    department = _department(text, org, substring) if org and text else None
    if department is None and org and guess:  # NER's places can rule out pieces
        department = _department(text, org, substring, guess)
    if department is None:
        department = _widen(text, guess.get("department"), institution)
    code = geo.get("country_code") or text and _stated_country(text)
    code = code or _country_of(guess.get("country") or "")
    state = geo.get("country_subdivision_name") or guess.get("state")
    if state and code in STATE_COUNTRIES:  # "GA" -> "Georgia"
        sub = pycountry.subdivisions.get(code=f"{code}-{state.strip(' .').upper()}")
        state = sub.name if sub else state
    country = pycountry.countries.get(alpha_2=code) if code else None
    country = country and getattr(country, "common_name", country.name)
    return {
        "affiliation_text": text,
        "ror_id": org and org["id"],
        "matched_by": matched_by,
        "department": department or None,
        "institution": institution,
        "city": geo.get("name") or guess.get("city"),
        "state": state if code in STATE_COUNTRIES else None,
        "country": country and COUNTRIES.get(country.lower(), country),
    }


def _resolve(jobs: list[tuple], ner) -> dict:
    """Each distinct (text, ROR IDs, hint) once: ROR lookups WORKERS at a time, then NER
    on the strings still missing a field, in one batch."""
    jobs = list(dict.fromkeys(jobs))
    with ThreadPoolExecutor(WORKERS) as pool:
        matches = dict(zip(jobs, pool.map(lambda job: _match(*job), jobs)))
    texts = list(dict.fromkeys(m[0] for m in matches.values() if _needs_ner(*m[:3])))
    todo = [t for t in texts if t not in _guesses] if ner else []
    _guesses.update(zip(todo, ner(todo) if todo else []))
    guesses = _guesses if ner else {}
    return {job: _fields(*m, guesses.get(m[0], {})) for job, m in matches.items()}


# --- OpenAlex ---------------------------------------------------------------------------


def openalex_works(pmids: list[str], dois: dict[str, str]) -> dict[str, list[dict]]:
    """Authorships per PMID, 50 PMIDs a request (100 results leave room for duplicate
    works), then by DOI for the PMIDs OpenAlex doesn't link."""
    found: dict[str, list[dict]] = {}
    select = "id,ids,authorships"

    def fetch(field: str, values, pmid_of) -> None:
        params = {"filter": f"{field}:{'|'.join(values)}", "per_page": 100}
        try:
            for work in _get(_openalex, OPENALEX_API, select=select, **params)[
                "results"
            ]:
                if len(work["authorships"]) >= 100:  # lists cut authors off at 100
                    url = f"{OPENALEX_API}/{work['id'].rsplit('/', 1)[-1]}"
                    work = _get(_openalex, url, select=select)
                if pmid := pmid_of(work["ids"]):
                    found.setdefault(pmid, work["authorships"])
        except requests.RequestException:  # e.g. a keyless daily budget used up: go on
            pass

    for chunk in batched(pmids, 50):
        fetch("pmid", chunk, lambda ids: ids["pmid"].rsplit("/", 1)[-1])
    missing = {pmid: doi for pmid, doi in dois.items() if pmid not in found}
    by_doi = {f"https://doi.org/{doi}".lower(): pmid for pmid, doi in missing.items()}
    for chunk in batched(by_doi, 50):
        fetch("doi", chunk, lambda ids: by_doi.get(ids.get("doi", "").lower()))
    return found


def _entry_ror(entry: dict, authorship: dict, text: str | None = None) -> str | None:
    """ROR ID of the institution OpenAlex linked to one of an author's strings. Of several,
    skip any under another linked one (the unit goes to the department), then take the one
    whose name the string (or `text`) spells out most completely."""
    institutions = {i["id"]: i for i in authorship["institutions"] if i.get("ror")}
    linked = [institutions[i] for i in entry["institution_ids"] if i in institutions]
    ids = {i["id"] for i in linked}
    linked = [i for i in linked if not ids & (set(i["lineage"]) - {i["id"]})] or linked
    words = _tokens(text or entry.get("raw_affiliation_string"))

    def spelled_out(institution: dict) -> tuple[float, int]:
        name = _words(institution["display_name"])
        return len(name & words) / max(len(name), 1), len(name & words)

    return max(linked, key=spelled_out)["ror"] if linked else None


def _hint(text: str | None, strings: list[tuple[dict, dict]]) -> str | None:
    """ROR ID OpenAlex gave the string among (entry, authorship) `strings` that holds most
    of this one's words, if it holds at least HINT_OVERLAP of them."""
    wanted = _words(_clean(text))
    shared = [len(wanted & _tokens(e["raw_affiliation_string"])) for e, _ in strings]
    if wanted and shared and max(shared) >= HINT_OVERLAP * len(wanted):
        return _entry_ror(*strings[shared.index(max(shared))], text)
    return None


def _openalex_authorship(author, orcid, authorships: list[dict], position: int):
    """The author's OpenAlex authorship: by ORCID, else surname, initial and position."""
    for a in authorships:
        if orcid and (a["author"].get("orcid") or "").endswith(orcid):
            return a
    names = [
        _tokens(a.get("raw_author_name")) | _tokens(a["author"].get("display_name"))
        for a in authorships
    ]
    surname = _tokens(text_of(author.find("LastName")))
    same = [i for i, n in enumerate(names) if surname and surname <= n]
    if len(same) > 1 and (initial := _ascii(text_of(author.find("ForeName")))[:1]):
        same = [
            i for i in same if initial in {t[0] for t in names[i] - surname}
        ] or same
    if len(same) == 1:
        return authorships[same[0]]
    return authorships[position] if position in same else None


def _author_jobs(author, position: int, authorships: list[dict]) -> tuple:
    """(ORCID, jobs for the author's PubMed strings, jobs for their OpenAlex ones), a job
    being (text, ROR IDs, ROR ID OpenAlex gave a string like it)."""
    orcid = text_of(author.find("Identifier[@Source='ORCID']")) or ""
    orcid = re.search(r"(\d{4})-?(\d{4})-?(\d{4})-?(\d{3}[\dX])", orcid)
    orcid = orcid and "-".join(orcid.groups())
    mine = None  # collective authors aren't matched to OpenAlex
    if author.find("LastName") is not None:
        mine = _openalex_authorship(author, orcid, authorships, position)
    # OpenAlex strings linked to an institution, the author's own first.
    strings = [(e, a) for a in authorships for e in a["affiliations"]]
    strings = [s for s in strings if s[0]["institution_ids"]]
    strings.sort(key=lambda s: s[1] is not mine)
    entries = []
    if mine:  # the author's OpenAlex affiliations; an institution with no string counts
        entries = mine["affiliations"] or [
            {"institution_ids": [i["id"]]} for i in mine["institutions"]
        ]
    openalex = []
    for e in entries:
        ror = _entry_ror(e, mine)
        openalex.append((e.get("raw_affiliation_string"), (ror,) if ror else (), None))
    pubmed = []
    for info in author.iterfind("AffiliationInfo"):
        ids = tuple(i.text.strip() for i in info.iterfind("Identifier[@Source='ROR']"))
        text = text_of(info.find("Affiliation"))
        # A ROR ID covers the whole string; an email address alone isn't an affiliation.
        for part in [text] if ids else _split_affiliations(_clean(text)):
            if ids or _clean(part):
                pubmed.append((part, ids, _hint(part, strings)))
    return orcid, pubmed, openalex


def resolve_articles(articles: list[tuple], ner=None, works=None) -> list[list[dict]]:
    """Resolve the authors of many articles.

    articles: [(pmid, doi or None, [<Author> elements]), ...]
    ner:      function([text, ...]) -> [{institution, department, city, state, country}];
              None to leave NER out
    works:    openalex_works() for these articles if already fetched; {} to leave OpenAlex out
    Returns, per article, one {"orcid": ..., "affiliations": [dict, ...]} per author.
    """
    pmids, dois = [p for p, _, _ in articles], {p: d for p, d, _ in articles if d}
    works = openalex_works(pmids, dois) if works is None else works
    plans = [
        [_author_jobs(a, i, works.get(pmid, [])) for i, a in enumerate(authors)]
        for pmid, _, authors in articles
    ]
    resolved = _resolve([j for plan in plans for _, pm, _ in plan for j in pm], ner)

    def kept(jobs: list, source: str) -> list[dict]:
        found = [resolved[j] for j in jobs]
        return [
            a | {"source": source} for a in found if a["institution"] or a["country"]
        ]

    # Authors whose PubMed affiliations come to nothing, or who have none, get OpenAlex's.
    fallback = [j for p in plans for _, pm, oa in p if not kept(pm, "") for j in oa]
    resolved |= _resolve(fallback, ner)
    return [
        [
            {"orcid": o, "affiliations": kept(pm, "pubmed") or kept(oa, "openalex")}
            for o, pm, oa in plan
        ]
        for plan in plans
    ]
