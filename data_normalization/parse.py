#!/usr/bin/env python3
import csv
from functools import lru_cache
from io import TextIOWrapper
import json
from pathlib import Path
import re
import sys

from argparse import ArgumentParser
from lxml import etree
from lxml.etree import _Element  # type: ignore
from gliner2 import GLiNER2

from data_normalization.affiliation_resolver import resolve_articles
from data_normalization.models import (
    COUNTRIES,
    ArticleIds,
    Author,
    Grant,
    MeshTerm,
    Article,
)

parser = ArgumentParser()
parser.add_argument(
    "file_path",
    type=str,
    help="Full XML file path to run analysis on.",
)
parser.add_argument(
    "--csv",
    action="store_true",
    help="Write parsed data to csv.",
)
parser.add_argument(
    "-o",
    "--output",
    help="Specify file to output results to.",
)
parser.add_argument(
    "-r",
    "--recover",
    action="store_true",
    help="Flag to indicate when to run parser in recovery mode to pick up where it left off.",
)
args = parser.parse_args()


BATCH_SIZE = 100  # OpenAlex's PMID limit per request

# Initialize gliner
extractor = GLiNER2.from_pretrained("fastino/gliner2-base-v1")
schema = extractor.create_schema().entities(
    {
        "institution": "A university, reasearch center, or institution where research happens",
        "department": "Department within an research institution",
        "city": {
            "description": "The city where an institution may reside",
            "threshold": 0.8,
        },
        "state": "The state where the city of the institution exists",
        "country": "The country where an institution resides",
    },
)


def get_required_text(element: _Element, xpath: str) -> str:
    text = element.findtext(xpath)

    if not text:
        raise ValueError(
            f"Expected element value missing: {xpath}\nElement:\n{etree.tostring(element, pretty_print=True)}"
        )
    return text.strip()


@lru_cache(maxsize=100000)
def get_affiliation_info_gliner(text: str | None) -> dict[str, str | None]:
    results: dict[str, str | None] = {
        "institution": None,
        "department": None,
        "city": None,
        "state": None,
        "country": None,
    }
    if text:
        entities = extractor.extract(text, schema, include_confidence=True)["entities"]

        for label in entities:
            top = 0
            for entity in entities[label]:
                if entity["confidence"] > top:
                    top = entity["confidence"]
                    if label == "country":
                        try:
                            results[label] = COUNTRIES[entity["text"].lower()]
                        except KeyError:
                            results[label] = None
                    else:
                        results[label] = entity["text"]

    return results


def parse_author_name(author: _Element) -> str:
    first_name = author.findtext(".//ForeName")
    last_name = author.findtext(".//LastName")
    if first_name:
        return f"{first_name} {last_name}" if last_name else first_name
    if last_name:
        return last_name

    return get_required_text(author, ".//CollectiveName")


def parse_authors(authors: list[_Element], resolved: list[dict]) -> list[Author]:
    author_list: list[Author] = []
    for author, result in zip(authors, resolved):
        primary = result["affiliations"][0] if result["affiliations"] else {}
        author_list.append(Author(name=parse_author_name(author), **primary))
    return author_list


def parse_mesh_terms(descriptors: list[_Element]) -> list[MeshTerm]:
    mesh_term_models: list[MeshTerm] = []
    for d in descriptors:
        mesh_term = MeshTerm(
            term=(d.text or "").strip(),
            ui=d.get("UI") or "",
            major_topic=d.get("MajorTopicYN") == "Y",
        )
        mesh_term_models.append(mesh_term)

    return mesh_term_models


def parse_year(article: _Element) -> str:
    try:
        return get_required_text(article, ".//Journal//Year")
    except ValueError:
        medline_date = article.findtext(".//Journal//MedlineDate")
        match = re.match(r"(\d{4})", medline_date) if medline_date else None
        return (
            match.group(1) if match else get_required_text(article, ".//Journal//Year")
        )


def parse_grant_list(grants: list[_Element]) -> list[Grant]:
    grant_list: list[Grant] = []

    for grant in grants:
        country = grant.findtext(".//Country")
        country_name = None
        if country:
            try:
                country_name = COUNTRIES[country.lower()]
            except KeyError:
                country_name = country
        grant_list.append(
            Grant(
                id=grant.findtext(".//GrantID"),
                agency=grant.findtext(".//Agency"),
                country=country_name,
            )
        )

    return grant_list


def parse_article_id_list(article_ids: list[_Element]) -> ArticleIds:
    doi = pmc = None

    for article_id in article_ids:
        if article_id.get("IdType") == "doi":
            doi = article_id.text
        elif article_id.get("IdType") == "pmc":
            pmc = article_id.text

    return ArticleIds(doi=doi, pmc=pmc)


def parse_publication_type_list(publication_types: list[_Element]) -> list[str]:
    types_list: list[str] = []

    for type in publication_types:
        text = type.text
        if text and not text.upper().startswith("RESEARCH SUPPORT"):
            types_list.append(text)

    return types_list


def parse_keyword_list(keywords: list[_Element]) -> list[str]:
    keyword_list: list[str] = []

    for keyword in keywords:
        text = keyword.text
        if text:
            keyword_list.append(text)

    return keyword_list


def parse_article(article, csvfile, authors: list[Author]) -> Article:
    pmid = get_required_text(article, ".//PMID")
    title = get_required_text(article, ".//ArticleTitle")

    pub_year_text = parse_year(article)
    pub_month = article.findtext(".//Journal//Month")

    journal = get_required_text(article, ".//Journal//Title")

    mesh_terms = parse_mesh_terms(
        article.findall(".//MeshHeadingList/MeshHeading/DescriptorName")
    )

    grant_list = parse_grant_list(article.findall(".//Grant"))
    # article_id_list
    article_id_list = parse_article_id_list(article.findall(".//ArticleId"))
    # publication_type_list
    publication_type_list = parse_publication_type_list(
        article.findall(".//PublicationType")
    )
    # keyword_list
    keyword_list = parse_keyword_list(article.findall(".//Keyword"))

    # Check for csv output option
    if csvfile:
        writer = csv.DictWriter(
            csvfile,
            fieldnames=[
                "pmid",
                "name",
                "department",
                "institution",
                "city",
                "country",
                "full_text",
            ],
        )
        for author in authors:
            writer.writerow(
                {
                    "pmid": pmid,
                    "name": author.name,
                    "department": author.department,
                    "institution": author.institution,
                    "city": author.city,
                    "country": author.country,
                    "full_text": author.affiliation_text,
                }
            )

    return Article(
        pmid=pmid,
        title=title,
        pub_year=int(pub_year_text),
        pub_month=pub_month,
        journal=journal,
        authors=authors,
        mesh_terms=mesh_terms,
        grant_list=grant_list,
        article_id_list=article_id_list,
        publication_type_list=publication_type_list,
        keyword_list=keyword_list,
    )


def write_batch(articles: list[_Element], jsonl_file, csvfile) -> None:
    authors = [a.findall(".//AuthorList/Author[@ValidYN='Y']") for a in articles]
    resolved = resolve_articles(
        [(get_required_text(a, ".//PMID"), au) for a, au in zip(articles, authors)],
        ner=get_affiliation_info_gliner,
    )
    for article, article_authors, article_resolved in zip(articles, authors, resolved):
        parsed = parse_article(
            article, csvfile, parse_authors(article_authors, article_resolved)
        )
        jsonl_file.write(json.dumps(parsed.model_dump()) + "\n")
        article.clear()
        while article.getprevious() is not None:
            del article.getparent()[0]


def main():
    # Gather args and file path for reading
    file_path = Path(args.file_path)

    # Check for file
    if not file_path.exists():
        raise FileNotFoundError(f"The file {file_path.__str__()} cannot be found")

    # Output file
    if args.output:
        output_path = Path(args.output)
        output_file_string = f"{output_path.parent}/{output_path.stem}"
    else:
        output_file_string = f"{file_path.parent}/{file_path.stem}"

    # Clear csv file if needed
    csv_file_path = Path(f"{output_file_string}.csv")
    csvfile = None
    if args.csv:
        with open(csv_file_path, "w", newline="") as csvfile:
            field_names = [
                "pmid",
                "name",
                "department",
                "institution",
                "city",
                "country",
                "full_text",
            ]
            writer = csv.DictWriter(csvfile, fieldnames=field_names)
            writer.writeheader()
        csvfile = open(csv_file_path, "a", newline="")

    # Recovery mode
    if not args.recover:
        open(f"{output_file_string}.jsonl", "w").close()
    # else:
    #     with open(f"{output_file_string}_progress.txt", "r") as progress:
    #         last_pmid = progress.readline()

    try:
        with open(f"{output_file_string}.jsonl", "a") as jsonl_file:
            with open(file_path, "rb") as xml_file:
                batch: list[_Element] = []
                for _, article in etree.iterparse(
                    xml_file, tag="PubmedArticle", recover=True
                ):
                    batch.append(article)
                    if len(batch) == BATCH_SIZE:
                        write_batch(batch, jsonl_file, csvfile)
                        batch = []
                if batch:
                    write_batch(batch, jsonl_file, csvfile)
    except etree.XMLSyntaxError as e:
        raise RuntimeError(f"Invalid XML in {file_path} at line {e.position[0]}") from e
    finally:
        if csvfile:
            csvfile.close()


if __name__ == "__main__":
    sys.exit(main())
