# Getting the DMHC Independent Medical Review dataset

ClaimFight uses the public California dataset **"Independent Medical Review (IMR) Determinations, Trend"**
(Department of Managed Health Care), which contains all IMR decisions administered by the DMHC since 2001.

1. Open https://data.chhs.ca.gov and search for "Independent Medical Review (IMR) Determinations, Trend"
   (also listed on catalog.data.gov).
2. Download the CSV resource.
3. Save it as `data/imr/imr_determinations.csv`.
4. Check it loads:

```bash
PYTHONPATH=src python -c "from claimfight.retrieval.imr import IMRIndex; i=IMRIndex('data/imr'); print(i.available, len(i.decisions), i.error)"
```

If the loader reports missing columns, it prints the actual header row. Add the new spelling to
`FIELDS` in `src/claimfight/retrieval/imr.py`; nothing else needs to change.

The data is de-identified public data. ClaimFight cites decisions as `imr:<ReferenceID>` and computes
overturn rates in code (`IMRIndex.base_rate`). The model never states a rate itself.
