# LocalKI

A document assistant for German tax offices that runs entirely on the office's own computer. You ask questions
about PDFs, scans, Excel workbooks and recordings, and it answers with the source next to every figure.
The interface is in German.

Nothing is sent to a cloud service. The language model runs locally through [Ollama](https://ollama.com).

> **Early software.** It has been used in one supervised pilot. It is not tax advice, and every figure should be checked
> against its source before you rely on it.

## What it does

- **Documents:** search and chat over PDF, DOCX, TXT, images and scans (OCR), kept separate per client.
- **Spreadsheets:** figures are computed from the workbook by code, not guessed by the model. If a figure can't be
  proven, the app refuses to answer instead of making one up.
- **Contradictions:** if the same label carries different values in different places, all of them are shown.
- **Recordings:** local transcription with timestamps. A figure that was only spoken is never treated as a fact.
- **DATEV:** proposes bookings from your own confirmed history and exports a Buchungsstapel for you to review.

## Set up (Windows)

You need Python 3.10 to 3.12, Node.js 18+, [Ollama](https://ollama.com) and, for scans, Tesseract.

```powershell
ollama pull qwen2.5:14b
ollama pull nomic-embed-text
copy backend\.env.example backend\.env
.\setup.bat
.\start.bat
```

Settings are in `backend/.env`. The default setup expects an NVIDIA GPU; set `RAG_BGE_DEVICE=cpu` if you have none.

## Tests

```powershell
cd backend
.venv\Scripts\python -m unittest discover -s engines\spreadsheet\tests -t .
```

This repository ships no data files. A few tests compare the export with DATEV's own published sample and are skipped
without it. To run them, download `EXTF_Buchungsstapel.csv` from developer.datev.de (DATEV-Format, Musterdaten) and
save it as `backend/engines/spreadsheet/tests/fixtures/datev_official_EXTF_Buchungsstapel.csv`.

Some code comments refer to internal planning documents (such as `PROJECT.md`) that aren't part of this repository.

## Licence

[AGPL-3.0](LICENSE), except the code listed in [THIRD_PARTY.md](THIRD_PARTY.md). DATEV is a trademark of DATEV eG. This project is not affiliated with or endorsed by DATEV.
