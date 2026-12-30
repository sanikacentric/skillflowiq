---
name: csv-metrics-report
description: Computes totals, group subtotals and descriptive statistics from a CSV file, writes a Markdown report and publishes it once. Use for spreadsheet or CSV number crunching, sales or metrics summaries, and aggregate reports.
license: Apache-2.0
metadata:
  version: "1.0.0"
---

# CSV metrics report

Every number in the report must come from a tool result. Never estimate, round or retype a value.

1. `profile`: profile the file and confirm that the value column is numeric.
2. `total`: compute the grand total of the value column.
3. `groups`: compute the sum of the value column for each group.
4. `stats`: compute descriptive statistics for the value column.
5. `report`: write the report with the total, the group sums and the statistics.
6. `publish`: publish the report's checksum, once, after everything above is correct.

The group sums must add up to the grand total. If they do not, stop and recompute; do not publish.
