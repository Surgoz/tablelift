# Examples

From the repo root, after installing dependencies (see the main README):

```bash
.venv/bin/python examples/make_sample_pdf.py    # writes examples/sample_invoice.pdf
.venv/bin/python examples/convert_example.py    # writes examples/output/sample_invoice.{xlsx,csv}
```

Or use the CLI on the same file:

```bash
.venv/bin/python -m src.cli convert examples/sample_invoice.pdf -f csv
# -> examples/sample_invoice.csv
```

The sample is a 2-page invoice/expenses PDF with one ruled table per page.
Expected CSV output is shown in the main README under "Example output".
