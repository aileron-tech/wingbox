# Wingbox v0.31.0

## Review the impact of a change

Run `wingbox impact-audit` on files, search results or tracked Git changes.
Save the JSON and open it as an offline HTML report. You can share the report
without the source checkout. Review local paths and project names before sharing.

```sh
wingbox build .
wingbox impact-audit --diff HEAD~1 --json > audit.json
wingbox impact-report audit.json --open
```

- Use `--search price` to find candidate files. Repeat `--repo PATH` for several projects.
- Filter by file name or test status, follow dependency paths and inspect the underlying records.
- Expand the coverage count to review files outside the graph. Their impact is unknown.

## Fixes

On Windows, `wingbox audit` can read Git history from the local snapshot to report frequently
changed files and estimate CI savings.
