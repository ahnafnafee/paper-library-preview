# DCXR Paper Library

Search PDFs, figures, tables, and reading notes on your computer with EmbeddingGemma 2. Browse by paper number, title, author, year, or venue. Open a result to see the matching page with highlights.

## Get started on Windows

1. Install [uv](https://docs.astral.sh/uv/) and run `uv python install 3.12`. The first search or indexing run needs access to the pinned [EmbeddingGemma 2 model](https://huggingface.co/google/embeddinggemma-2). If prompted, authenticate with Hugging Face locally.
2. Clone this repository and put your PDFs in its root folder. You can add Markdown, text, subtitle files, and images alongside them.
3. Run **Open Paper Library.cmd**. Select **Index progress** and start indexing, or run **Resume Paper Indexing.cmd**. The first run downloads dependencies and model weights. The library uses CUDA when available and falls back to CPU.
4. Open [Paper Library](http://127.0.0.1:8879/). Try a question, an exact phrase such as `"flow state"`, or a combined query such as `"flow state" & exercise || exergame`.

**Paper Index Progress.cmd** reports indexing status. **Search Papers.cmd** opens interactive search. For example, run these commands from the repository root in PowerShell.

```powershell
uv run _kb_build/embed_index/paper_index.py library update
uv run _kb_build/embed_index/paper_index.py library search "exercise intensity" --group visual
uv run _kb_build/embed_index/paper_index.py library status
```

## Save PDFs with Tampermonkey

While the library is running, open [Browser PDF import](http://127.0.0.1:8879/import), install the userscript and pair your browser. Hover over a PDF link and choose **Preview in Papers**, or use the Tampermonkey menu. Review the document, optionally edit the title, then choose **Save to Papers**. The library assigns the next number, cleans the Windows filename and detects byte-identical duplicates.

For a PDF already open in Firefox, drag the site icon beside its address onto the import page. You can also drop a downloaded PDF there. The optional toolbar extension source lives in `_kb_build/paper_library/browser_extension`. The Tampermonkey workflow works independently.

## Background indexing

The open library checks for new PDFs. To check every 12 hours while signed in even when the library is closed, run the following from PowerShell. The scheduler expects uv at `%USERPROFILE%\.local\bin\uv.exe` and uses Python 3.12's windowless launcher.

```powershell
.\_kb_build\paper_library\auto-index.ps1 -Register
```

The task runs once on registration. Check `_kb_build/paper_library/index/auto-index.log` for its latest output. To stop scheduled indexing, disable **DCXR Paper Library Automatic Index** in Windows Task Scheduler.

## Data and version control

The server listens on loopback. Embedding and OCR run locally. Citation lookup can send paper titles and DOIs to Crossref and DataCite. Browser import fetches the selected PDF from its source and transfers it to the local server.

Git tracks an explicit list of program files. Papers, notes, citation overrides, pairing data, generated indexes and logs stay out of commits by default. Add new source paths to `.gitignore` when extending the app. The bundled font and icon license files are in `_kb_build/paper_library/assets`.
