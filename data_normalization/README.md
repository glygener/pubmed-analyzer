# Parse Script Usage
```
python -m data_normalization.parse [-h] [--csv] [-o, --output OUTPUT] file_path
```
parses a given PubMed results XML file into a JSON file, pulling out each article's pmid, title, publication month and year, journal name, and author information
* -h: show usage information
* --csv: optional flag tells the script to output a flat csv file with author information in addition to JSON output
* -o, --output OUTPUT: specify file to output results to.
* file_path: full path to the XML file to be parsed

# Parsing script and affiliation resolver explanation

Turns a PubMed XML file into JSON Lines, one article per line, with each author's
affiliations resolved into department, institution, city, state, country and ROR ID.

| File | What it does |
|---|---|
| `parse.py` | Reads the XML, builds the `Article` models, writes the output. Loads GLiNER. |
| `affiliation_resolver.py` | Resolves authors' affiliations using ROR, OpenAlex and GLiNER. |
| `models.py` | Pydantic models (`Article`, `Author`, ...) and the `COUNTRIES` name map. |

## parse_pubmed.py

1. `etree.iterparse` streams `<PubmedArticle>` elements. They're collected 1,000 at a time
   (`BATCH_SIZE`), and each element is freed after it's written.
2. For each batch, `resolve_articles` gets every author's affiliations in one pass:
   (PMID, DOI and `<Author ValidYN="Y">` elements in, affiliations out).
3. `parse_article` builds the `Article` model and writes it with `model_dump_json()`. If an
   article fails (no title, for example), it's skipped with a message on stderr.
4. `-r` reads the PMIDs already in the .jsonl and skips them. It first drops a half-written
   last line left by a crash.
5. `--csv` is written from the finished .jsonl at the end: one row per author, with their
   first affiliation.

Paths are anchored (`MedlineCitation/Article/...`, `PubmedData/ArticleIdList/...`). A loose
`.//ArticleId` would also match the IDs in an article's reference list.

`ner()` is the GLiNER call: it takes a list of strings and returns one dict per string, with
the most confident entity per label. The label descriptions in `schema` are part of what
GLiNER sees, so editing them, even fixing a typo, changes the results.

## affiliation_resolver.py

`resolve_articles(articles, ner)` works per batch:

1. **OpenAlex.** `openalex_works` fetches the authorships for 50 PMIDs per request. PMIDs
   OpenAlex doesn't know are then looked up by DOI.
2. **Match authors.** `_openalex_authorship` pairs each PubMed author with an OpenAlex
   authorship: by ORCID, then surname, then first initial, then position.
3. **Make jobs.** `_author_jobs` builds one job per affiliation string: (text, ROR IDs from
   PubMed, hint).
   - A string is split on `;` when every part has at least three comma-separated pieces.
     A string with a ROR ID is never split.
   - The hint is the ROR ID OpenAlex gave the most similar OpenAlex string. That string must
     contain at least 80% of this string's words (`HINT_OVERLAP`).
4. **Find the institution** (`_match`, 4 strings at a time). It tries, in order: the ROR ID
   from PubMed, the OpenAlex hint, then ROR's own affiliation matching.
   - A bare unit with no country, like "Department of Biological Sciences", isn't sent to ROR
     matching, which tends to pick a wrong institution for those.
   - A hint or match in a different country from the one the string ends with is dropped
     (`_same_country`).
5. **NER.** `_needs_ner` marks strings that still lack a field. GLiNER runs once for all of
   them in the batch.
6. **Fill the fields** (`_fields`):
   - Institution, city, state and country come from the ROR record.
   - The department comes from the text around the institution's name (`_department`).
   - GLiNER fills whatever is still empty.
7. **Fallback.** Authors whose PubMed strings give nothing, or who have none, get their
   OpenAlex affiliations instead.

Each author comes back as `{"orcid": ..., "affiliations": [...]}`. Each affiliation has
`affiliation_text`, `ror_id`, `matched_by` (`identifier` / `openalex` / `ror` / None),
`department`, `institution`, `city`, `state`, `country` and `source` (`pubmed` /
`openalex`). The first affiliation's fields are copied onto the `Author`. `orcid`, `ror_id`
and the full `affiliations` list are only kept if `Author` declares those fields; pydantic
drops unknown fields by default.

`resolve_articles(..., ner=None)` leaves GLiNER out, and `works={}` leaves OpenAlex out.
`compare_sources.py` uses these to run each resource on its own.

### Network behaviour

- **Failed requests** (connection errors, 429 and 5xx responses) are retried 5 times with
  growing pauses, about 30 seconds in total.
- **Rate limits.** If a server sends `Retry-After`, urllib3 waits exactly that long, with no
  upper limit.
- **When a request still fails**, the run goes on without that resource:
  - a ROR failure leaves the string to GLiNER alone;
  - an OpenAlex failure means no hints or fallback for that group of articles.

  Nothing in the output flags this except an empty `ror_id`/`matched_by`. Since `-r` skips
  articles that are already written, rerun from scratch after a long outage.
- **Caching** is in memory only (`lru_cache` and `_guesses`), so each run starts fresh.