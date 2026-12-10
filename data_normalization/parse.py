#!/usr/bin/env python3
"""Parse a PubMed XML file into JSON Lines (and optionally CSV), resolving affiliations.

Articles that fail to parse are reported on stderr. --recover skips the PMIDs already in
the .jsonl, so a rerun does those and whatever the last run didn't reach.
"""

import csv
import json
import re
import sys
from argparse import ArgumentParser
from operator import itemgetter
from pathlib import Path

import torch
from gliner2 import GLiNER2
from lxml import etree

from data_normalization.affiliation_resolver import resolve_articles, text_of
from data_normalization.models import COUNTRIES, Article, ArticleIds, Author
from data_normalization.models import Grant, MeshTerm

BATCH_SIZE = 1000  # articles resolved together
ARTICLE = "MedlineCitation/Article"
ARTICLE_ID = "PubmedData/ArticleIdList/ArticleId"  # the article's, not its references'
CSV_FIELDS = [
    "pmid",
    "name",
    "department",
    "institution",
    "city",
    "country",
    "full_text",
]

extractor = GLiNER2.from_pretrained("fastino/gliner2-base-v1")
if torch.cuda.is_available():
    extractor.to("cuda")
city = {"description": "The city where an institution may reside", "threshold": 0.8}
schema = extractor.create_schema().entities(
    {
        "institution": "A university, reasearch center, or institution where research happens",
        "department": "Department within an research institution",
        "city": city,
        "state": "The state where the city of the institution exists",
        "country": "The country where an institution resides",
    }
)


def ner(texts: list[str]) -> list[dict]:
    """GLiNER's most confident entity per label, for many texts at once."""
    results = extractor.batch_extract(texts, schema, 32, include_confidence=True)
    top = itemgetter("confidence")
    entities = (r["entities"].items() for r in results)
    return [{k: max(v, key=top)["text"] for k, v in e if v} for e in entities]


def text(element, path: str) -> str | None:
    return text_of(element.find(path))


def texts(element, path: str) -> list[str]:
    return [t for e in element.iterfind(path) if (t := text_of(e))]


def required(element, path: str) -> str:
    if value := text(element, path):
        return value
    raise ValueError(f"Missing {path}")


def author(e, resolved: dict) -> Author:
    name = " ".join(filter(None, [text(e, "ForeName"), text(e, "LastName")]))
    affiliations = resolved["affiliations"]
    return Author(
        name=name or required(e, "CollectiveName"),
        orcid=resolved["orcid"],
        affiliations=affiliations,
        **(affiliations[0] if affiliations else {}),
    )


def grant(e) -> Grant:
    country = text(e, "Country")
    country = country and COUNTRIES.get(country.lower(), country)
    return Grant(id=text(e, "GrantID"), agency=text(e, "Agency"), country=country)


def mesh_term(d) -> MeshTerm:
    major = d.get("MajorTopicYN") == "Y"
    return MeshTerm(term=text_of(d), ui=d.get("UI"), major_topic=major)


def parse_article(article, pmid: str, authors: list, resolved: list[dict]) -> Article:
    # "2000 Jul-Sep", "1998 Dec-1999 Jan"
    pub_date = text(article, f"{ARTICLE}/Journal/JournalIssue/PubDate")
    types = texts(article, f"{ARTICLE}/PublicationTypeList/PublicationType")
    types = [t for t in types if not t.upper().startswith("RESEARCH SUPPORT")]
    mesh = "MedlineCitation/MeshHeadingList/MeshHeading/DescriptorName"
    return Article(
        pmid=pmid,
        title=required(article, f"{ARTICLE}/ArticleTitle"),
        pub_year=int(re.search(r"\d{4}", pub_date).group()),
        pub_month=text(article, f"{ARTICLE}/Journal/JournalIssue/PubDate/Month"),
        journal=required(article, f"{ARTICLE}/Journal/Title"),
        authors=[author(a, r) for a, r in zip(authors, resolved)],
        mesh_terms=[mesh_term(d) for d in article.iterfind(mesh)],
        grant_list=[grant(g) for g in article.iterfind(f"{ARTICLE}/GrantList/Grant")],
        article_id_list=ArticleIds(
            doi=text(article, f"{ARTICLE_ID}[@IdType='doi']"),
            pmc=text(article, f"{ARTICLE_ID}[@IdType='pmc']"),
        ),
        publication_type_list=types,
        keyword_list=texts(article, "MedlineCitation/KeywordList/Keyword"),
    )


def write_batch(batch: list, out) -> None:
    articles = [
        (
            text(a, "MedlineCitation/PMID"),
            text(a, f"{ARTICLE_ID}[@IdType='doi']"),
            a.findall(f"{ARTICLE}/AuthorList/Author[@ValidYN='Y']"),
        )
        for a in batch
    ]
    resolved = resolve_articles(articles, ner)
    for element, (pmid, _, authors), result in zip(batch, articles, resolved):
        try:
            parsed = parse_article(element, pmid, authors, result)
            out.write(parsed.model_dump_json() + "\n")
        except Exception as error:
            print(f"PMID {pmid} skipped: {error!r}", file=sys.stderr)
        element.clear()
        while element.getprevious() is not None:
            del element.getparent()[0]


def written_pmids(path: Path) -> set[str]:
    """PMIDs already in the output; a line cut off by a crash is dropped."""
    lines = path.read_bytes().splitlines(keepends=True) if path.exists() else []
    if lines and not lines[-1].endswith(b"\n"):
        lines.pop()
        path.write_bytes(b"".join(lines))
    return {json.loads(line)["pmid"] for line in lines}


def main() -> None:
    parser = ArgumentParser()
    parser.add_argument("file_path", help="Full XML file path to run analysis on.")
    parser.add_argument("--csv", action="store_true", help="Write parsed data to csv.")
    parser.add_argument("-o", "--output", help="Specify file to output results to.")
    parser.add_argument(
        "-r",
        "--recover",
        action="store_true",
        help="Flag to indicate when to run parser in recovery mode to pick up where it left off.",
    )
    args = parser.parse_args()
    base = Path(args.output or args.file_path).with_suffix("")
    jsonl = Path(f"{base}.jsonl")
    done = written_pmids(jsonl) if args.recover else set()
    mode = "a" if done else "w"
    with open(jsonl, mode) as out:
        batch = []
        for _, e in etree.iterparse(args.file_path, tag="PubmedArticle", recover=True):
            if text(e, "MedlineCitation/PMID") in done:
                e.clear()
                continue
            batch.append(e)
            if len(batch) == BATCH_SIZE:
                write_batch(batch, out)
                batch = []
        write_batch(batch, out)
    if args.csv:  # one row per author, with their first affiliation
        with open(jsonl) as src, open(f"{base}.csv", "w", newline="") as dst:
            writer = csv.DictWriter(dst, CSV_FIELDS, extrasaction="ignore")
            writer.writeheader()
            for article in map(json.loads, src):
                for a in article["authors"]:
                    a.update(pmid=article["pmid"], full_text=a.get("affiliation_text"))
                    writer.writerow(a)


if __name__ == "__main__":
    main()
