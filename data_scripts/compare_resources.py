#!/usr/bin/env python3
"""Compare what each resource finds for the authors of a PubMed XML file.

Every author goes through four setups:
  gliner    your first script: GLiNER on the author's first affiliation string, as written
  ror       the string's ROR ID from PubMed, else ROR's affiliation matching (no OpenAlex, no NER)
  openalex  the institutions OpenAlex links to the author: name, ROR ID and country only
  combined  the full resolver, as parse_pubmed.py runs it

It prints, per field, how many authors each setup covers, and for each pair of single
resources how often both have a value, whether those values agree, and how often only one
has it (that one filling the other's gap). -o writes every author's values from each setup,
one article per line, to look at individual papers.
"""

import json
from argparse import ArgumentParser
from collections import Counter
from itertools import combinations

import pycountry
from lxml import etree

from data_normalization import affiliation_resolver as resolver
from data_normalization.models import COUNTRIES
from data_normalization.parse import ARTICLE, ARTICLE_ID, BATCH_SIZE, ner, text

FIELDS = ["institution", "ror_id", "department", "city", "state", "country"]
SINGLE = ["gliner", "ror", "openalex"]
PROVIDES = {  # fields a setup can give at all
    "gliner": set(FIELDS) - {"ror_id"},
    "ror": set(FIELDS),
    "openalex": {"institution", "ror_id", "country"},
    "combined": set(FIELDS),
}


def gliner(texts: list[str | None]) -> list[dict]:
    """Your first script's result per string: GLiNER's top entity for each label, the
    country only where COUNTRIES knows it."""
    todo = [t for t in texts if t]
    found = dict(zip(todo, ner(todo)))
    rows = []
    for t in texts:
        guess = dict(found.get(t, {}))
        if guess.get("country"):
            guess["country"] = COUNTRIES.get(guess["country"].lower())
        rows.append({f: [guess[f]] if guess.get(f) else [] for f in FIELDS})
    return rows


def values(affiliations: list[dict]) -> dict:
    """A resolver result's values per field, across all of the author's affiliations."""
    return {f: [a[f] for a in affiliations if a.get(f)] for f in FIELDS}


def openalex_values(authorship: dict | None) -> dict:
    """What OpenAlex itself says about the author's institutions."""
    institutions = authorship["institutions"] if authorship else []
    row = {f: [] for f in FIELDS}
    row["institution"] = [i["display_name"] for i in institutions]
    row["ror_id"] = [i["ror"] for i in institutions if i.get("ror")]
    row["country"] = [i["country_code"] for i in institutions if i.get("country_code")]
    return row


def _key(field: str, value: str):
    """What two values are compared on: ISO code for countries, the ROR ID itself, and
    for the rest the longer words of the name, with state codes spelled out ('GA')."""
    if field == "country":
        return (
            value
            if len(value) == 2 and value.isupper()
            else resolver._country_of(value)
        )
    if field == "ror_id":
        return value
    if field == "state" and len(value) == 2:  # US first: "WA" is Washington
        for country in ("US", "CA", "AU", "IN", "BR", "MX"):
            if state := pycountry.subdivisions.get(code=f"{country}-{value.upper()}"):
                value = state.name
                break
    return frozenset(resolver._words(value))


def agree(field: str, a: list[str], b: list[str]) -> bool:
    """Whether two setups share a value: the same country or ROR ID, or names where one
    has all of the other's words ('University of Georgia' and 'The University of Georgia').
    """
    for x in [_key(field, v) for v in a]:
        for y in [_key(field, v) for v in b]:
            if not (x and y):
                continue
            if x == y or isinstance(x, frozenset) and (x <= y or y <= x):
                return True
    return False


def compare(batch: list) -> list[dict]:
    """Each article's authors with what every setup found for them."""
    entries = [
        (
            text(a, "MedlineCitation/PMID"),
            text(a, f"{ARTICLE_ID}[@IdType='doi']"),
            a.findall(f"{ARTICLE}/AuthorList/Author[@ValidYN='Y']"),
        )
        for a in batch
    ]
    pmids, dois = [p for p, _, _ in entries], {p: d for p, d, _ in entries if d}
    works = resolver.openalex_works(pmids, dois)
    combined = resolver.resolve_articles(entries, ner, works=works)
    ror = resolver.resolve_articles(entries, works={})
    first = [a.findtext(".//Affiliation") for _, _, authors in entries for a in authors]
    baseline = iter(gliner(first))
    records = []
    for (pmid, _, authors), comb, ror_only in zip(entries, combined, ror):
        rows = []
        for i, (author, c, r) in enumerate(zip(authors, comb, ror_only)):
            mine = author.find(
                "LastName"
            ) is not None and resolver._openalex_authorship(
                author, c["orcid"], works.get(pmid, []), i
            )
            name = [text(author, "ForeName"), text(author, "LastName")]
            row = {
                "name": " ".join(filter(None, name)) or text(author, "CollectiveName")
            }
            row |= {"gliner": next(baseline), "ror": values(r["affiliations"])}
            row |= {
                "openalex": openalex_values(mine),
                "combined": values(c["affiliations"]),
            }
            rows.append(row)
        records.append({"pmid": pmid, "in_openalex": pmid in works, "authors": rows})
    for element in batch:
        element.clear()
        while element.getprevious() is not None:
            del element.getparent()[0]
    return records


def report(records: list[dict]) -> None:
    authors = [row for r in records for row in r["authors"]]
    found = sum(r["in_openalex"] for r in records)
    print(
        f"{len(records)} articles ({found} found in OpenAlex), {len(authors)} authors\n"
    )

    coverage = Counter()
    for row in authors:
        for f in FIELDS:
            coverage["any single", f] += any(row[s][f] for s in SINGLE)
            for s in SINGLE + ["combined"]:
                coverage[s, f] += bool(row[s][f])
    columns = SINGLE + ["combined", "any single"]
    print("Authors with a value (- where the setup never gives that field)")
    print(f"{'':12}" + "".join(f"{c:>14}" for c in columns))
    for f in FIELDS:
        cells = [
            (
                f"{coverage[c, f]} ({coverage[c, f] / max(len(authors), 1):.0%})"
                if f in PROVIDES.get(c, FIELDS)
                else "-"
            )
            for c in columns
        ]
        print(f"{f:12}" + "".join(f"{c:>14}" for c in cells))

    print("\nPairs: both have a value (of which agree / differ), or only one has it")
    print(
        f"{'':32}{'both':>8}{'agree':>8}{'differ':>8}{'only 1st':>10}{'only 2nd':>10}"
    )
    for f in FIELDS:
        for a, b in combinations(SINGLE, 2):
            if f not in PROVIDES[a] or f not in PROVIDES[b]:
                continue
            n = Counter()
            for row in authors:
                if row[a][f] and row[b][f]:
                    n["agree" if agree(f, row[a][f], row[b][f]) else "differ"] += 1
                elif row[a][f] or row[b][f]:
                    n[1 if row[a][f] else 2] += 1
            both = n["agree"] + n["differ"]
            label = f"{f}: {a} / {b}"
            print(
                f"{label:32}{both:>8}{n['agree']:>8}{n['differ']:>8}{n[1]:>10}{n[2]:>10}"
            )


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("file_path", help="Full XML file path to run analysis on.")
    parser.add_argument("-o", "--output", help="Write each article's comparison here.")
    args = parser.parse_args()
    records, batch = [], []
    for _, element in etree.iterparse(
        args.file_path, tag="PubmedArticle", recover=True
    ):
        batch.append(element)
        if len(batch) == BATCH_SIZE:
            records += compare(batch)
            batch = []
    records += compare(batch)
    report(records)
    if args.output:
        with open(args.output, "w") as out:
            out.writelines(json.dumps(r) + "\n" for r in records)


if __name__ == "__main__":
    main()
