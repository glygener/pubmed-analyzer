"""Fill department, institution, city, state and country for PubMed authors, in batches.

Each affiliation is built field by field from whatever is available: identifiers in
<AffiliationInfo> (looked up in ROR), the ROR ID OpenAlex gave the same string, ROR's
affiliation matching and the string itself. Your NER function (GLiNER or an LLM) is only
called when a field is still missing after those. Authors with no affiliation in PubMed
get this article's affiliations from OpenAlex.

OpenAlex is queried 100 PMIDs per request; ROR lookups are cached, so each ID or
string is only sent once per run. Affiliations are resolved WORKERS at a time, so ROR
requests overlap each other and the NER calls, which run one at a time.
"""

import os
import re
import threading
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from itertools import batched

import pycountry
import requests
from anyascii import anyascii
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

from data_normalization.models import COUNTRIES

STATE_COUNTRIES = {
    "US",
    "CA",
    "AU",
    "IN",
    "BR",
    "MX",
}  # `state` is None everywhere else
ROR_API = "https://api.ror.org/v2/organizations"
OPENALEX_API = "https://api.openalex.org/works"
OPENALEX_BATCH = 100  # most PMIDs per filter, and most results per page
# Affiliations resolved at once. At typical ROR response times, 4 stays near the 2,000 requests
# per 5 minutes ROR documents, whether or not it is enforcing it.
WORKERS = int(os.environ.get("AFFILIATION_WORKERS", "4"))


def _session(headers: dict) -> requests.Session:
    session = requests.Session()
    session.headers.update({k: v for k, v in headers.items() if v})
    # Retries 429s and 5xx with backoff, honoring Retry-After.
    retry = Retry(total=5, backoff_factor=1, status_forcelist=(429, 500, 502, 503, 504))
    session.mount(
        "https://", HTTPAdapter(max_retries=retry, pool_maxsize=max(10, WORKERS))
    )
    return session


_openalex_key = os.environ.get("OPENALEX_API_KEY")
_ror = _session({"Client-Id": os.environ.get("ROR_CLIENT_ID")})
_openalex = _session(
    {"Authorization": f"Bearer {_openalex_key}" if _openalex_key else None}
)


def _get(session: requests.Session, url: str, **params) -> dict | None:
    resp = session.get(url, params=params or None, timeout=30)
    if resp.status_code == 404:
        return None
    resp.raise_for_status()
    return resp.json()


@lru_cache(maxsize=10_000)
def _country_code(name: str | None) -> str | None:
    """ISO2 code for a country name that COUNTRIES has already normalized."""
    try:
        return pycountry.countries.lookup(name).alpha_2 if name else None
    except LookupError:
        return None


def _country_name(code: str | None) -> str | None:
    """Country name for an ISO2 code, in your COUNTRIES naming where it has one."""
    country = pycountry.countries.get(alpha_2=code) if code else None
    if country is None:
        return None
    name = getattr(country, "common_name", country.name)
    return COUNTRIES.get(name.lower(), name)


_US_STATES = {s.name.casefold() for s in pycountry.subdivisions.get(country_code="US")}
_US_STATE_CODES = {s.code[3:] for s in pycountry.subdivisions.get(country_code="US")}


def _stated_country(text: str) -> str | None:
    """ISO2 code of the country the string ends with ('..., Bethesda, MD 20894, USA' -> 'US').

    Unlike NER, this can't pick a country out of an institution's name ('Beth Israel').
    Postal codes are dropped and shorter endings tried ('515041 Guangdong China' -> 'CN').
    A US state name or code counts as the US, since US addresses often stop there:
    'Boston, MA' isn't Morocco, and 'University of New Mexico' isn't in Mexico.
    The cost: an address ending in the country Georgia reads as the US state.
    """
    words = [w for w in text.rsplit(",", 1)[-1].split() if not re.search(r"\d", w)]
    for i in range(len(words)):
        candidate = " ".join(words[i:]).strip(" .;")
        if candidate.casefold() in _US_STATES or candidate in _US_STATE_CODES:
            return "US"
        if not candidate[
            :1
        ].isupper():  # "and" isn't Andorra's code, nor "the" a country
            continue
        mapped = COUNTRIES.get(candidate.casefold())
        if (mapped or len(candidate) >= 3) and (
            code := _country_code(mapped or candidate)
        ):
            return code
    return None


def _clean(text: str | None) -> str | None:
    """Drop emails, 'none' placeholders, footnote marks, a dangling 'and' and extra whitespace."""
    text = re.sub(
        r"\s*(?:(?:electronic address|e-?mail(?: address)?)\s*:?\s*)?\S+@\S+",
        "",
        text or "",
        flags=re.I,
    )
    text = re.sub(
        r",\s*(?:none|n/a)\.?(?=\s*(?:,|$))", "", text, flags=re.I
    )  # "European Bioinformatics Institute, none."
    text = " ".join(text.split())
    # "Joseph Zaia is at Boston University, ..." / "... Ireland. M. Kane and L. Joshi are with the Glycoscience Group, ..."
    text = re.sub(r"^.{0,150}?\b(?:is|are) (?:at|with) ", "", text)
    text = re.sub(r"\.\s+[^;]{0,150}?\b(?:is|are) (?:at|with) ", "; ", text)
    # Leading footnote marks and lead-ins: "‡Dept", "From the Dept", "the Dept", "a Dept", "1 Dept", "1] Dept", "2Dept",
    # "Authors' Affiliations: Dept", "Contribution from the Dept"
    text = re.sub(
        r"^(?:[^\w(\"'«]+|\d{1,2}(?:[\].]\s*|\s+|(?=[A-Z][a-z]))|[a-z]\s+(?=[A-Z])|(?:From\s+)?the\s+|From\s+|and\s+"
        r"|Authors?['’]?\s+Affiliations?:\s*|Contribution\s+from\s+)+",
        "",
        text,
    )
    text = re.sub(
        r"(?:[\s,;]+and)+$", "", text.strip(" .;,")
    )  # "..., Hiroshima 734-8553, Japan, and"
    return text.strip(" .;,") or None


def _split_affiliations(text: str | None) -> list[str | None]:
    """'Dept A, Univ B, City, Country; Dept C, Univ D, City, Country' -> one string per affiliation.

    Only splits when every part has at least three comma-separated pieces, so
    'Dept of X; Dept of Y, Univ Z, City, Country' stays whole.
    """
    parts = (text or "").split(";")
    return parts if len(parts) > 1 and all(p.count(",") >= 2 for p in parts) else [text]


# --- ROR -------------------------------------------------------------------------------


@lru_cache(maxsize=100_000)
def ror_record(source: str, value: str) -> dict | None:
    """ROR record for a ROR ID, or for a GRID ID / ISNI via ROR's external_ids search."""
    if source == "ROR":
        return _get(_ror, f"{ROR_API}/{value.strip().rstrip('/').rsplit('/', 1)[-1]}")
    if source == "ISNI":  # PubMed may give a URL; ROR stores "0000 0001 2198 2953"
        digits = re.sub(r"[^0-9X]", "", value.upper())[-16:]
        value = " ".join(digits[i : i + 4] for i in range(0, 16, 4))
    items = (_get(_ror, ROR_API, query=f'"{value.strip()}"') or {}).get("items") or []
    return items[0] if items else None


@lru_cache(maxsize=200_000)
def ror_match(text: str) -> tuple[dict | None, str | None]:
    """ROR's chosen match for a free-text affiliation, and the substring it matched on."""
    items = (_get(_ror, ROR_API, affiliation=text) or {}).get("items") or []
    chosen = next((i for i in items if i.get("chosen")), None)
    return (chosen["organization"], chosen.get("substring")) if chosen else (None, None)


def _geo(org: dict) -> dict:
    return ((org.get("locations") or [{}])[0]).get("geonames_details") or {}


_WRITTEN_AS = {
    "HK": "CN",
    "MO": "CN",
    "TW": "CN",
}  # "Pokfulam, Hong Kong, China", "Hualien, Taiwan, Republic of China"


def _same_country(org: dict | None, code: str | None) -> dict | None:
    """Drop a match in a different country from the one the affiliation string ends with."""
    if not (org and code):
        return org
    found = _geo(org).get("country_code")
    return org if _WRITTEN_AS.get(found, found) == _WRITTEN_AS.get(code, code) else None


def _is_country(piece: str) -> bool:
    """Whether a comma-separated piece is just a country name ('Japan', 'United States', 'USA')."""
    piece = piece.strip(" .")
    mapped = COUNTRIES.get(piece.casefold())
    return piece[:1].isupper() and bool(
        (mapped or len(piece) >= 3) and _country_code(mapped or piece)
    )


def _locate(text: str, org: dict, substring: str | None) -> tuple[int, int] | None:
    """Where the institution is named in the string: its own names, then its parent's
    ('Institute of Chemistry, Center X, Slovak Academy of Sciences'), then ROR's substring,
    then the comma-separated piece sharing most words with one of its names, acronyms included
    ('University Hospital Clementino Fraga Filho' for 'Hospital Universitário Clementino Fraga Filho').
    """
    lowered = text.casefold()
    names = [n["value"] for n in org["names"] if "acronym" not in n["types"]]
    parents = [
        r["label"] for r in org.get("relationships") or [] if r.get("type") == "parent"
    ]
    matched = (
        [substring] if substring and substring != text else []
    )  # ROR's substring can be the whole string
    for candidates in (names, parents, matched):
        hits = sorted(
            (p, -len(n))
            for n in candidates
            if n and (p := lowered.find(n.casefold())) >= 0
        )
        if hits:
            return hits[0][0], hits[0][0] - hits[0][1]
    best, span = 0.6, None
    for piece in re.finditer(r"[^,;]+", text):
        words = _name_tokens(piece.group())
        for name in [n["value"] for n in org["names"]] + parents:
            wanted = _words(name)
            if wanted and len(wanted & words) / len(wanted) > best:
                best, span = len(wanted & words) / len(wanted), (
                    piece.start(),
                    piece.end(),
                )
    return span


def _department(
    text: str, org: dict, substring: str | None, stated: str | None, guess: dict
) -> str | None:
    """Units named alongside the institution in the string.

    'Dept of X, Univ of Y, Athens, GA, USA' -> 'Dept of X' (before the institution's name)
    'Univ of Y, Dept of X'                  -> 'Dept of X' (after it, only when the string has no address
                                               and exactly one unit is left once place names are dropped)
    """
    if (span := _locate(text, org, substring)) is None:
        return None
    start, end = span
    head = text[:start]
    before = re.sub(r"[\s,;]*(\bthe)?\s*$", "", head, flags=re.I)
    if before and not re.search(
        r"[,;]\s*(?:the\s+)?$", head, flags=re.I
    ):  # the name starts inside a piece
        cut = max(before.rfind(","), before.rfind(";"))
        earlier, partial = (
            before[: max(cut, 0)].rstrip(" ,;"),
            before[cut + 1 :].strip(),
        )
        if re.search(
            r"(?:\s(?:and|at|of|to|in|for|from)|[-–&/])$", partial
        ):  # a unit of its own
            # "Center X, The Research Institute at <Nationwide Children's Hospital>" -> "Center X"
            # "Britton Chance Center at <Wuhan National Laboratory ...>"              -> "Britton Chance Center"
            before = earlier or re.sub(
                r"(?:\s+(?:and|at|of|to|in|for|from)|\s*[-–&/])+$", "", partial
            )
        elif (
            len(partial.split()) <= 2
        ):  # part of the name: "Shemyakin-Ovchinnikov <Institute of Bioorganic Chemistry>"
            before = earlier
    # A country inside means several affiliations run together; keep the units after it:
    # "..., Hokkaido University, Sapporo 001-0021, Japan, Dept of X, <Saga University>" -> "Dept of X"
    for piece in list(re.finditer(r"[^,;]+", before))[::-1]:
        country, _, rest = piece.group().partition(" and ")
        if _is_country(country):
            before = (
                (rest + before[piece.end() :]).strip(" ,;")
                if rest
                else before[piece.end() :].strip(" ,;")
            )
            break
    # Pieces that only repeat the institution's own name: "Institute of Chemistry, Center X, <...>" for the
    # Institute of Chemistry of the Slovak Academy of Sciences -> "Center X"
    own = set().union(
        *(_words(n["value"]) for n in org["names"] if "acronym" not in n["types"])
    )
    pieces = [p.strip() for p in re.split(r"[,;]", before)]
    if any(p and _words(p) <= own for p in pieces):
        before = ", ".join(p for p in pieces if p and not _words(p) <= own)
    if before or stated or re.search(r"\d", text):  # an address follows the institution
        return before or None
    # Drop place names that follow the institution: its own city/state, or ones NER tagged
    geo = _geo(org)
    places = {
        (v or "").casefold()
        for v in (
            geo.get("name"),
            geo.get("country_subdivision_name"),
            guess.get("city"),
            guess.get("state"),
        )
    }
    rest = re.sub(r"^\s*\([^)]*\)", "", text[end:])  # "<Name> (BNLMS)"
    after = [
        re.sub(r"^(?:and|the)\s+", "", s.strip(" .")) for s in re.split(r"[,;]", rest)
    ]
    kept = [
        s for s in after if s and s.casefold() not in places and not _stated_country(s)
    ]
    return kept[0] if len(kept) == 1 else None


def _widen(
    text: str | None, fragment: str | None, institution: str | None
) -> str | None:
    """NER often tags part of a unit ('Chemistry' in 'Institute of Chemistry'); use the whole
    comma-separated piece it sits in, unless that piece names the institution."""
    for piece in re.finditer(r"[^,;]+", text or "") if fragment else ():
        if fragment.casefold() in piece.group().casefold():
            whole = _clean(piece.group())
            return (
                fragment
                if institution and institution.casefold() in (whole or "").casefold()
                else whole
            )
    return fragment


_BARE_UNIT = re.compile(
    r"(?:departments?|dept\b|divisions?|sections?|laborator(?:y|ies)|units?|programs?|groups?|teams?)\b[^,;]*$",
    re.I,
)


# --- one affiliation -------------------------------------------------------------------


_ner_lock = threading.Lock()


@lru_cache(maxsize=200_000)
def resolve_affiliation(
    text: str | None,
    ids: tuple[tuple[str, str], ...] = (),
    ner=None,
    hint: str | None = None,
) -> dict:
    """Merge identifier lookup, OpenAlex's ROR ID and ROR matching for one affiliation, and NER
    when those leave a field missing.

    ids:  ((source, value), ...) with source in ROR, GRID, ISNI, best first.
    ner:  function(text) -> dict with institution/department/city/state/country, e.g. your
          get_affiliation_info_gliner, or an LLM call returning the same keys.
    hint: ROR ID that OpenAlex assigned to this same string, tried before ROR matching.
    """
    text = _clean(text)
    stated = _stated_country(text) if text else None

    org, substring, matched_by = (
        next(filter(None, (ror_record(*i) for i in ids)), None),
        None,
        "identifier",
    )
    if org is None and text and hint:
        org, matched_by = _same_country(ror_record("ROR", hint), stated), "openalex"
    if org is None and text and not (stated is None and _BARE_UNIT.match(text)):
        # (not for a bare "Department of Biological Sciences": ROR matched it to an institute in Moscow)
        (org, substring), matched_by = ror_match(text), "ror"
        org = _same_country(org, stated)

    found: dict = {}
    if org:
        geo = _geo(org)
        names = [n["value"] for n in org["names"] if "acronym" not in n["types"]]
        found = {
            "ror_id": org["id"],
            "institution": next(
                (n["value"] for n in org["names"] if "ror_display" in n["types"]),
                names[0],
            ),
            "department": (
                _department(text, org, substring, stated, {}) if text else None
            ),
            "city": geo.get("name"),
            "state": geo.get("country_subdivision_name"),
            "country_code": geo.get("country_code"),
        }
    code = found.get("country_code") or stated

    # NER only when a field is still missing (the department above comes with an institution).
    guess: dict = {}
    complete = (
        found.get("department")
        and found.get("city")
        and code
        and (found.get("state") or code not in STATE_COUNTRIES)
    )
    if ner and text and not complete:
        with (
            _ner_lock
        ):  # GLiNER isn't safe to call from several threads; ROR requests carry on meanwhile
            guess = ner(text) or {}
        # Again with NER's city/state, which can rule out place names after the institution
        if org and not found["department"]:
            found["department"] = _department(text, org, substring, stated, guess)
    code = code or _country_code(guess.get("country"))
    state = found.get("state") or guess.get("state")
    if state and code in STATE_COUNTRIES:
        subdivision = pycountry.subdivisions.get(
            code=f"{code}-{state.strip(' .').upper()}"
        )
        state = subdivision.name if subdivision else state  # "GA" -> "Georgia"
    else:
        state = None

    return {
        "affiliation_text": text,
        "ror_id": found.get("ror_id"),
        "matched_by": matched_by if org else None,
        "department": found.get("department")
        or _widen(
            text,
            guess.get("department"),
            found.get("institution") or guess.get("institution"),
        ),
        "institution": found.get("institution") or guess.get("institution"),
        "city": found.get("city") or guess.get("city"),
        "state": state,
        "country": _country_name(code) or guess.get("country"),
    }


# --- OpenAlex --------------------------------------------------------------------------


def openalex_authorships(pmids) -> dict[str, list[dict]]:
    """Authorships for each PMID that OpenAlex has, 100 works per request."""
    found: dict[str, list[dict]] = {}
    for chunk in batched(dict.fromkeys(str(p) for p in pmids), OPENALEX_BATCH):
        page = 1
        while True:
            data = (
                _get(
                    _openalex,
                    OPENALEX_API,
                    filter="pmid:" + "|".join(chunk),
                    select="id,ids,authorships",
                    per_page=OPENALEX_BATCH,
                    page=page,
                )
                or {}
            )
            for work in data.get("results") or []:
                pmid = ((work.get("ids") or {}).get("pmid") or "").rsplit("/", 1)[-1]
                authorships = work.get("authorships") or []
                if (
                    len(authorships) >= 100
                ):  # lists show the first 100 authors; the single-work lookup has all
                    single = _get(
                        _openalex,
                        f"{OPENALEX_API}/{work['id'].rsplit('/', 1)[-1]}",
                        select="authorships",
                    )
                    authorships = (single or {}).get("authorships") or authorships
                found.setdefault(pmid, authorships)
            if page * OPENALEX_BATCH >= (data.get("meta") or {}).get("count", 0):
                break
            page += 1
    return found


def _entry_ror(entry: dict, authorship: dict) -> str | None:
    """ROR ID of the institution OpenAlex linked to one of an author's affiliation strings.

    When it linked several, drop any that sits under another linked one (OpenAlex's lineage:
    Griffith University's Institute for Glycomics when the university is linked too), so the
    unit ends up in the department; then take the one whose name the string spells out most
    completely (a lab's university over CNRS); ties go to the longer name, then to OpenAlex's order.
    """
    institutions = {
        i["id"]: i for i in authorship.get("institutions") or [] if i.get("ror")
    }
    linked = [
        institutions[i] for i in entry.get("institution_ids") or [] if i in institutions
    ]
    ids = {i["id"] for i in linked}
    linked = [
        i for i in linked if not ids & (set(i.get("lineage") or []) - {i["id"]})
    ] or linked
    words = _name_tokens(entry.get("raw_affiliation_string"))

    def spelled_out(institution: dict) -> tuple[float, int]:
        name = _words(institution.get("display_name"))
        return (len(name & words) / len(name), len(name & words)) if name else (0.0, 0)

    return max(linked, key=spelled_out)["ror"] if linked else None


def _entries(authorship: dict) -> list[dict]:
    """An author's OpenAlex affiliations; institutions with no string still count."""
    return authorship.get("affiliations") or [
        {"institution_ids": [i["id"]]} for i in authorship.get("institutions") or []
    ]


def _rors_by_text(authorships: list[dict]) -> dict[str, str]:
    """Cleaned affiliation string -> ROR ID OpenAlex gave it, across all authors of a work."""
    out: dict[str, str] = {}
    for authorship in authorships:
        for entry in authorship.get("affiliations") or []:
            key, ror = (
                _clean(entry.get("raw_affiliation_string")) or ""
            ).casefold(), _entry_ror(entry, authorship)
            if key and ror:
                out.setdefault(key, ror)
    return out


def _name_tokens(text: str | None) -> set[str]:
    """Lowercase ASCII word tokens ('Łukasz Søren' -> {'lukasz', 'soren'}), for comparing names."""
    return set(re.findall(r"[a-z]+", anyascii(text or "").casefold()))


def _words(name: str | None) -> set[str]:
    """A name's tokens without short words, so 'Institute of Chemistry of the X' is fully spelled out
    by 'Institute of Chemistry, ..., X' (names made only of short words, like 'MIT', keep them).
    """
    tokens = _name_tokens(name)
    return {t for t in tokens if len(t) > 3} or tokens


def _openalex_authorship(
    author, orcid: str | None, authorships: list[dict], position: int
) -> dict | None:
    """Match by ORCID, then by surname (by position if the surname appears twice)."""
    if orcid:
        for a in authorships:
            if ((a.get("author") or {}).get("orcid") or "").endswith(orcid):
                return a
    surname = _name_tokens(author.findtext("LastName"))
    if not surname:
        return None
    same = [
        a
        for a in authorships
        if surname <= _name_tokens(a.get("raw_author_name"))
        or surname <= _name_tokens((a.get("author") or {}).get("display_name"))
    ]
    if len(same) == 1:
        return same[0]
    return (
        authorships[position]
        if position < len(authorships) and authorships[position] in same
        else None
    )


# --- many articles at once -------------------------------------------------------------


def _ids(affiliation_info) -> tuple[tuple[str, str], ...]:
    rank = {"ROR": 0, "GRID": 1, "ISNI": 2}
    pairs = [
        ((i.get("Source") or "").upper(), (i.text or "").strip())
        for i in affiliation_info.findall("Identifier")
    ]
    return tuple(
        sorted(((s, v) for s, v in pairs if s in rank and v), key=lambda p: rank[p[0]])
    )


def _orcid_of(author) -> str | None:
    for ident in author.findall("Identifier"):
        m = re.search(r"(\d{4})-?(\d{4})-?(\d{4})-?(\d{3}[\dX])", ident.text or "")
        if (ident.get("Source") or "").upper() == "ORCID" and m:
            return "-".join(m.groups())
    return None


def resolve_articles(articles: list[tuple[str, list]], ner=None) -> list[list[dict]]:
    """Resolve the authors of many articles, with one OpenAlex request per 100 articles.

    articles: [(pmid, [<Author> elements]), ...]
    Returns, per article, one {"orcid": ..., "affiliations": [dict, ...]} per author, in order.
    """
    works = openalex_authorships(pmid for pmid, _ in articles)
    plans = []  # per article, per author: (orcid, source, jobs)
    for pmid, authors in articles:
        authorships = works.get(str(pmid), [])
        by_text = _rors_by_text(authorships)
        plan = []
        for position, author in enumerate(authors):
            orcid = _orcid_of(author)
            # Collective/group authors aren't matched to OpenAlex.
            authorship = (
                _openalex_authorship(author, orcid, authorships, position)
                if author.findtext("LastName")
                else None
            )
            entries = _entries(authorship) if authorship else []
            # An AffiliationInfo holding only an email address counts as no affiliation.
            infos = [
                i
                for i in author.findall("AffiliationInfo")
                if _clean(i.findtext("Affiliation")) or _ids(i)
            ]

            if infos:
                source, jobs = "pubmed", []
                for info in infos:
                    ids = _ids(
                        info
                    )  # identifiers describe the whole AffiliationInfo, so don't split those
                    parts = (
                        [info.findtext("Affiliation")]
                        if ids
                        else _split_affiliations(_clean(info.findtext("Affiliation")))
                    )
                    for text in parts:
                        hint = by_text.get((_clean(text) or "").casefold())
                        if (
                            hint is None
                            and len(infos) == len(parts) == len(entries) == 1
                        ):  # one on each side: same affiliation
                            hint = _entry_ror(entries[0], authorship)
                        jobs.append((text, ids, hint))
            else:
                source = "openalex"
                jobs = [
                    (
                        e.get("raw_affiliation_string"),
                        (("ROR", r),) if (r := _entry_ror(e, authorship)) else (),
                        None,
                    )
                    for e in entries
                ]

            plan.append((orcid, source, jobs))
        plans.append(plan)

    # Each distinct (text, ids, hint) once, WORKERS at a time.
    unique = list(
        dict.fromkeys(job for plan in plans for _, _, jobs in plan for job in jobs)
    )
    with ThreadPoolExecutor(WORKERS) as pool:
        resolved = dict(
            zip(
                unique,
                pool.map(
                    lambda job: resolve_affiliation(job[0], job[1], ner, job[2]), unique
                ),
            )
        )

    return [
        [
            {
                "orcid": orcid,
                "affiliations": [
                    {**a, "source": source}
                    for a in map(resolved.get, jobs)
                    if a["institution"] or a["country"]
                ],
            }
            for orcid, source, jobs in plan
        ]
        for plan in plans
    ]
