<div align="center">

<img src="pdfairy-fairy-logo.png" width="150" alt="PDFairy fairy sitting on a PDF">

# PDFairy ✦

<img src="https://readme-typing-svg.demolab.com?font=Georgia&weight=700&size=22&duration=2800&pause=900&color=E97BB3&center=true&vCenter=true&width=460&lines=Little+magic+for+everyday+files.;Convert.+Compress.+Create.+Done." alt="Animated PDFairy welcome message">

<p>
  <a href="#what-can-it-do">Features</a> &nbsp;·&nbsp;
  <a href="#start-here">Start here</a> &nbsp;·&nbsp;
  <a href="#a-few-honest-notes">Notes</a>
</p>

<img src="https://img.shields.io/badge/local--first-4A164F?style=for-the-badge&labelColor=2D0F36" alt="Local first">
<img src="https://img.shields.io/badge/no%20account%20needed-F7ABD0?style=for-the-badge&labelColor=E97BB3" alt="No account needed">
<img src="https://img.shields.io/badge/PDF%20tools-9271F2?style=for-the-badge&labelColor=5F1D63" alt="PDF tools">

</div>

<br>

> A small, private file toolbox with a little fairy magic. PDFairy helps you turn everyday documents and images into the file you actually need — without confusing screens or fake downloads.

## What can it do?

| ✦ | Tool | A little magic it does |
|:--:|---|---|
| ⇄ | Convert | PDF, TXT, Word, PowerPoint, Excel, JPG, PNG and WebP conversions where they make sense. |
| ⇣ | Compress | Make PDFs and images smaller, with optional target size. |
| ✎ | Edit PDF | Add text, typed signatures and permanent redactions. |
| ⊞ | Merge PDFs | Combine PDF files in the order you choose. |
| ✂ | Split PDF | Extract specific pages or split a PDF into individual pages. |
| ⌁ | Sign PDF | Add a typed signature to the page and position you choose. |

<div align="center">

<img src="pdfairy-favicon.png" width="72" alt="PDFairy favicon">

**Tiny details. Proper files. No unnecessary fuss.**

</div>

## Start here

You only need Python 3.10+.

```bash
python -m pip install -r requirements.txt      # runtime
python -m pip install -r requirements-dev.txt  # only if you want to run the tests
python server.py
```

Then open [http://127.0.0.1:8080](http://127.0.0.1:8080) in your browser. ✨

> For Word, PowerPoint and Excel to PDF conversion, install LibreOffice and make sure `soffice` is available on your computer.

## A few honest notes

- Browser image work stays in your browser. PDF and document tools use the local server you start.
- PDF → DOCX recovers text, so very complex layouts may not look identical.
- The editor adds text/signatures and makes redactions permanent. It does not work like a Word document editor.
- Password-protected PDFs need to be unlocked first.

## Check that everything is working

```bash
python tests/test_api.py
python tests/test_regressions.py
```

<div align="center">

### Made with soft colours, sharp files and a pinch of ✦ magic.

<sub>PDFairy · local-first file tools</sub>

</div>

**Production setup:** See [`PRODUCTION.md`](PRODUCTION.md) for environment variables, Docker, Render, staging, security, container limits, and launch checklist.
