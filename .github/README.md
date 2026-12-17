<div align="center"><a name="readme-top"></a>

<img src="../_kb_build/paper_library/browser_extension/save.png" alt="Save to Papers" width="64" height="64">

<h1>paper-library-preview</h1>

**Find the page you remember.**<br>
Search **papers, figures, tables and reading notes** locally with EmbeddingGemma 2.

[**Quick start**](#quick-start) · [**Features**](#features) · [**PDF import**](#pdf-import) · [**Command line**](#command-line) · [**Feedback**][issues]

[![Python][python-badge]][python] [![Windows][windows-badge]](#quick-start) [![Model][model-badge]][model]<br>
[![Stars][stars-badge]][stars] [![Issues][issues-badge]][issues]

</div>

Start with a question like *How does exercise intensity affect flow?* Filter the results to figures and tables, preview the matching page, then open the original PDF at that page. The browser interface and command line share the same local index.

<details>
<summary><kbd>Table of contents</kbd></summary>

- [Quick start](#quick-start)
- [Features](#features)
- [Search the library](#search-the-library)
- [PDF import](#pdf-import)
- [Background indexing](#background-indexing)
- [Command line](#command-line)
- [Local data and development](#local-data-and-development)

</details>

## Quick start

Install [uv][uv] on Windows and run these commands in PowerShell.

```powershell
git clone https://github.com/ahnafnafee/paper-library-preview.git
cd paper-library-preview
uv python install 3.12
& ".\Open Paper Library.cmd"
```

Put your PDFs in the repository root. Add notes, images or subtitle files alongside them. Open [Paper Library][library] and choose **Index progress → Index now**. The first run downloads the dependencies and [model weights][model]. Sign in to Hugging Face locally if prompted. The library uses CUDA when available and otherwise runs on the CPU.

## Features

| Feature | What it does |
| :-- | :-- |
| **Semantic search** | Find related passages and visual results even when the wording differs. |
| **Page previews** | Read a highlighted page alongside the results and open the source PDF. |
| **ADHD Mode** | Open a Verdana reading copy from a paper card. |
| **Markdown preview** | Read formatted notes with a source toggle. |
| **Library browser** | Scan thumbnails and citations, then sort by paper number, title, author, year or venue. |
| **PDF import** | Preview a paper before saving it with a numbered, Windows-compatible filename. Duplicate files are detected by content. |
| **Incremental indexing** | Pick up new and changed PDFs while browsing or on a 12-hour Windows schedule. |

## Search the library

| Query | Use it to |
| :-- | :-- |
| `exercise intensity and immersion` | Search by meaning. |
| `"flow state"` | Require an exact phrase. |
| `"flow state" & exercise` | Require both terms. |
| `exercise \|\| exergame` | Match either term. |

Choose **Paper text**, **Figures & tables** or **Notes & context** to narrow a search. The browser remembers your sorting preferences and theme.

## Reading copies

Click **ADHD Mode** on a paper card for a single-column Verdana reading copy. The paper title opens the original PDF. Click **Read note** on papers with a linked note, or **Markdown preview** on a Markdown result. The note reader has a **View Markdown source** toggle.

The library reuses matching PDFs in `Reading Copies` by source SHA-256, including previously generated copies. Live indexing, **Index now**, the manual indexing launcher, and scheduled indexing generate missing copies in the local cache after PDFs settle. A reading tab refreshes while its copy is being prepared. The converter preserves original page crops where reflow is unreliable.

Install the [papers-to-markdown reading prerequisites](https://github.com/ahnafnafee/papers-to-markdown/blob/main/docs/reading-guide.md). The library looks for its checkout at `%USERPROFILE%\Documents\GitHub\papers-to-markdown`. Set `PAPER_LIBRARY_CONVERTER` to your checkout directory if you use another location. Restart the library to pick up the setting.

## PDF import

1. Keep the library running and open [Browser PDF import][import].
2. Install **Paper Library PDF Import** in Tampermonkey, return to the import page and click **Pair this browser**.
3. Hover over a PDF link and select **Preview in Papers**. You can also choose **Preview PDF in Papers** from the Tampermonkey menu.
4. Choose **Preview details** to check the proposed filename, citation, DOI, page count and duplicate status. Edit the paper title if needed, preview again, then click **Save to Papers**. The library assigns the next available number when you save.

For a website-created `blob:https://…` PDF, keep the source page open with the userscript active. Paste the address into **PDF URL** on the import page and select **Save PDF to Papers**. The source tab reads the PDF and sends it to your local library.

For a private `blob:moz-extension://…` PDF, press **Ctrl+S** in Firefox and save it to Downloads. Open [Browser PDF import][import], click **Preview latest download**, check the document and choose **Save to Papers**. This works without Tampermonkey. If you saved elsewhere, use the file picker on the paired import page.

<details>
<summary>Upgrading from an earlier userscript or using the toolbar extension</summary>

If Tampermonkey lists two versions after the name change, disable the older script and pair the new one once. Reload any article tabs that were open during installation.

The optional [Save to Papers extension](../_kb_build/paper_library/browser_extension) provides a toolbar action for the current tab. The Tampermonkey workflow works independently.

</details>

## Background indexing

The open library watches for new PDFs. To check every 12 hours while signed in with the library closed, run the following command from the repository root.

```powershell
.\_kb_build\paper_library\auto-index.ps1 -Register
```

The task runs once on registration. It uses Python 3.12's windowless launcher and expects uv at `%USERPROFILE%\.local\bin\uv.exe`. Check `%LOCALAPPDATA%\Paper Library Preview\auto-index.log` for the latest run. To stop scheduled checks, disable **Paper Library Automatic Index** in Windows Task Scheduler.

### Using the library on multiple PCs

Keep the papers and existing index folders in the shared library. Each PC can reuse compatible embeddings from the synced index. Index updates, citation refreshes, generated reading copies, and their locks live under `%LOCALAPPDATA%\Paper Library Preview`. Existing shared locks can remain in place. Restart the updated app on each PC so it uses local locks.

New papers sync through OneDrive and each PC indexes them as they arrive. New embeddings stay in the PC's local cache. If you import papers on both PCs, let each import sync before starting another to avoid assigning the same number twice.

## Command line

| Windows launcher | Action |
| :-- | :-- |
| **Open Paper Library.cmd** | Start the local server and open the browser. |
| **Resume Paper Indexing.cmd** | Index new sources and resume interrupted work. |
| **Paper Index Progress.cmd** | Show indexing progress and errors. |
| **Search Papers.cmd** | Start an interactive search. |

<details>
<summary>Run individual commands with uv</summary>

```powershell
uv run _kb_build/embed_index/paper_index.py library update
uv run _kb_build/embed_index/paper_index.py library search "exercise intensity" --group visual
uv run _kb_build/embed_index/paper_index.py library metadata --missing
uv run _kb_build/embed_index/paper_index.py library status
```

</details>

## Local data and development

The server listens on loopback. Embedding and OCR run locally. Citation lookup can send titles and DOIs to Crossref and DataCite. Browser import fetches the selected PDF from its source and transfers it to the local server.

Git tracks an explicit list of application files. Papers, notes, citation overrides, pairing data, indexes and logs stay out of commits by default. Add new source paths to [the allowlist](../.gitignore). The bundled fonts and icons include their [license files](../_kb_build/paper_library/assets).

<div align="right">

[Back to top ↑](#readme-top)

</div>

[uv]: https://docs.astral.sh/uv/
[python]: https://www.python.org/downloads/
[model]: https://huggingface.co/google/embeddinggemma-2
[library]: http://127.0.0.1:8879/
[import]: http://127.0.0.1:8879/import
[python-badge]: https://img.shields.io/badge/Python-3.12-21523c?style=flat-square&labelColor=30343b
[windows-badge]: https://img.shields.io/badge/Windows-PowerShell-21523c?style=flat-square&labelColor=30343b
[model-badge]: https://img.shields.io/badge/EmbeddingGemma-2-21523c?style=flat-square&labelColor=30343b
[stars-badge]: https://img.shields.io/github/stars/ahnafnafee/paper-library-preview?style=flat-square&labelColor=30343b&color=637089
[issues-badge]: https://img.shields.io/github/issues/ahnafnafee/paper-library-preview?style=flat-square&labelColor=30343b&color=637089
[stars]: https://github.com/ahnafnafee/paper-library-preview/stargazers
[issues]: https://github.com/ahnafnafee/paper-library-preview/issues
