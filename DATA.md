# Data attribution

This project is a visualization of third-party data. The code is MIT
licensed (see `LICENSE`); the data is not.

## Catalogue data

- Source: Kaggle dataset `ledecanteur/fragrantica-perfumes`
  (marked "Free to use"), fetched through a public Git-LFS mirror
  (`PullenN9163/scentiq`). Snapshot: September 2026.
- The dump is scraped from Fragrantica (fragrantica.com). Perfume
  names, brands, notes, and community votes belong to their respective
  owners. This project is an independent, non-commercial analysis and
  is not affiliated with or endorsed by Fragrantica.
- The raw dump is not redistributed in this repository. Download it
  with `download_dataset.sh` and import it yourself.

## Community reviews

- Review text is collected from Fragrantica pages and from the FragDB
  dataset (https://github.com/FragDB/fragrance-database). Reviews are
  stored locally for analysis; they are not redistributed.

## Vendored code

- `clickhouse/shared/chsql.js` is a prebuilt bundle of
  `clickhouse-sql-syntax` (github.com/valerypetrov/clickhouse-sql-syntax),
  used only for SQL syntax highlighting in the Playground.
