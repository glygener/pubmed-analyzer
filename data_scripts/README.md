## compare_resources.py usage

```
python compare_resources.py [-h] [-o, --output OUTPUT] file_path
```

compares what each resource finds for the authors of a given PubMed results XML file. Each author goes through four setups: GLiNER alone, ROR alone, OpenAlex alone, and the full resolver. The script then prints, for each field (institution, ROR ID, department, city, state, country), how many authors each setup covers. For each pair of single resources, it also prints how often both have a value and whether those values agree, and how often only one of them has a value.

* -o, --output OUTPUT: optional; also write every author's values from each setup to this file, as JSON Lines with one article per line
file_path: full path to the XML file to be compared