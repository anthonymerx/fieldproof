"""fieldproof CLI: extract, verify, serve."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import NoReturn

import typer
import uvicorn

from fieldproof import __version__
from fieldproof._reports import check_report_destination, write_report
from fieldproof.document.loader import EmptyDocumentError, load_pdf
from fieldproof.document.model import Document
from fieldproof.extract.anthropic_provider import DEFAULT_MODEL, AnthropicExtractor
from fieldproof.extract.base import ExtractionError, ExtractionResult, read_extraction_json
from fieldproof.extract.fixture_provider import FixtureExtractor
from fieldproof.extract.openai_provider import OpenAIExtractor
from fieldproof.schemas import BUILTIN_SCHEMAS, resolve_schema
from fieldproof.verify.engine import verify as run_verify

app = typer.Typer(
    name="fieldproof",
    help="Document extraction that shows its work: every field linked to the words it came from.",
    no_args_is_help=True,
)


def _print_version(value: bool) -> None:
    if value:
        typer.echo(f"fieldproof {__version__}")
        raise typer.Exit


def _text_streams() -> None:
    """Make stdout and stderr able to carry any text.

    A pipe or a file gets UTF-8: before 3.15, Python on Windows gives it the system's code
    page, where a file name outside it raised ``UnicodeEncodeError``. A terminal keeps its
    own encoding and shows a character it cannot encode as an escape.
    """
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:  # replaced by something that isn't a text file
            continue
        if stream.isatty():
            reconfigure(errors="backslashreplace")
        else:
            reconfigure(encoding="utf-8")


@app.callback()
def _options(
    version: bool = typer.Option(
        False, "--version", callback=_print_version, is_eager=True, help="show the version and exit"
    ),
) -> None:
    _text_streams()


def _fail(message: str, code: int = 1) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=code)


def _load_document(
    path: Path, *, ocr_missing_pages: bool = False, ocr_all_pages: bool = False
) -> Document:
    """The PDF, or a one-line error: a file that isn't a PDF is the caller's to
    fix, and pdfplumber's own exception for it is a page of traceback."""
    if ocr_missing_pages and ocr_all_pages:
        _fail("choose either --ocr-missing-pages or --ocr-all-pages", code=2)
    if ocr_missing_pages or ocr_all_pages:
        from fieldproof.document.ocr import load_pdf_with_ocr

        try:
            document = load_pdf_with_ocr(path, mode="all" if ocr_all_pages else "missing")
        except Exception as exc:
            _fail(f"could not load {path} with page OCR: {exc}")
        if document.ocr is not None:
            typer.echo(f"OCR: {document.ocr.note}", err=True)
        return document
    try:
        return load_pdf(path)
    except EmptyDocumentError:
        # Lazy import keeps the OCR extra optional for native text PDFs.
        from fieldproof.document.ocr import load_scanned_pdf

        try:
            document = load_scanned_pdf(path)
        except Exception as exc:
            _fail(f"could not OCR {path}: {exc}")
        assert document.ocr is not None
        typer.echo(f"OCR: {document.ocr.note}", err=True)
        return document
    except Exception as exc:  # pdfplumber raises a variety of parse errors
        _fail(f"could not read {path} as a PDF: {exc}")


def _check_conventions(number_style: str | None, date_order: str | None) -> None:
    """Refuse a mistyped --number-style or --date-order before any work is done."""
    if number_style not in (None, "decimal", "thousands"):
        _fail(f"--number-style must be decimal or thousands, not {number_style!r}", code=2)
    if date_order not in (None, "dmy", "mdy"):
        _fail(f"--date-order must be dmy or mdy, not {date_order!r}", code=2)


@app.command()
def extract(
    document: Path = typer.Argument(..., exists=True, readable=True, help="PDF to extract from"),
    schema: str = typer.Option(
        "invoice", "--schema", help=f"one of: {', '.join(sorted(BUILTIN_SCHEMAS))}"
    ),
    provider: str = typer.Option(
        "fixture",
        "--provider",
        help="fixture, anthropic or openai (OpenAI-compatible chat endpoint)",
    ),
    fixture: Path | None = typer.Option(
        None, "--fixture", help="stored JSON extraction to replay (required for --provider fixture)"
    ),
    model: str | None = typer.Option(
        None, "--model", help=f"Model ID (required for openai; Anthropic default: {DEFAULT_MODEL})"
    ),
    base_url: str | None = typer.Option(
        None, "--base-url", help="OpenAI-compatible API root, including /v1 if required"
    ),
    max_tokens: int = typer.Option(
        16000,
        "--max-tokens",
        min=1,
        help="output token limit for live extraction providers",
    ),
    number_style: str | None = typer.Option(
        None,
        "--number-style",
        help='fallback for "60.000" when no number convention is observed: '
        "decimal (sixty) or thousands (sixty thousand); conflicting conventions need review",
    ),
    date_order: str | None = typer.Option(
        None,
        "--date-order",
        help='fallback for "03/04/2026" when no date convention is observed: '
        "dmy or mdy; conflicting conventions need review",
    ),
    ocr_missing_pages: bool = typer.Option(
        False,
        "--ocr-missing-pages",
        help="OCR pages without native words; preserve native pages (requires local OCR)",
    ),
    ocr_all_pages: bool = typer.Option(
        False,
        "--ocr-all-pages",
        help="OCR every rendered page and replace native text (requires local OCR)",
    ),
    out: Path = typer.Option(..., "--out", help="where to write the verified result JSON"),
) -> None:
    """Extract a schema from DOCUMENT, ground and verify it, write the result to --out."""
    _check_conventions(number_style, date_order)
    schema_cls = BUILTIN_SCHEMAS.get(schema)
    if schema_cls is None:
        typer.echo(
            f"error: unknown schema {schema!r}; choose one of {sorted(BUILTIN_SCHEMAS)}", err=True
        )
        raise typer.Exit(code=2)

    if provider not in ("fixture", "anthropic", "openai"):
        _fail(f"unknown provider {provider!r}", code=2)
    if provider == "fixture" and fixture is None:
        _fail("--provider fixture requires --fixture <path>", code=2)

    if provider == "openai" and (not base_url or not model):
        _fail("--provider openai requires --base-url and --model", code=2)
    if base_url and provider != "openai":
        _fail("--base-url requires --provider openai", code=2)

    protected = (
        (document, fixture) if provider == "fixture" and fixture is not None else (document,)
    )
    try:
        check_report_destination(out, protected)
    except OSError as exc:
        _fail(f"cannot write report: {exc}", code=2)

    doc = _load_document(document, ocr_missing_pages=ocr_missing_pages, ocr_all_pages=ocr_all_pages)
    try:
        if fixture is not None and provider == "fixture":
            result = FixtureExtractor(fixture_path=fixture).extract(doc, schema_cls)
        elif provider == "openai":
            assert base_url and model
            result = OpenAIExtractor(
                base_url,
                model,
                api_key=os.getenv("FIELDPROOF_OPENAI_API_KEY"),
                max_tokens=max_tokens,
            ).extract(doc, schema_cls)
        else:
            result = AnthropicExtractor(
                model=model or DEFAULT_MODEL, max_tokens=max_tokens
            ).extract(doc, schema_cls)
    except (ExtractionError, OSError) as exc:
        _fail(str(exc))

    report = run_verify(
        result.data,
        doc,
        default_number_style=number_style,  # type: ignore[arg-type]
        default_date_order=date_order,  # type: ignore[arg-type]
    )
    # Write the registry key ("invoice"), not result.schema_name (the class
    # name, "Invoice") - so `fieldproof verify result.json doc.pdf` on our
    # own output resolves the schema without needing resolve_schema's
    # class-name fallback below.
    payload = {**result.to_dict(), "schema": schema, "report": report.to_dict()}
    try:
        write_report(out, json.dumps(payload, indent=2), protected)
    except OSError as exc:
        _fail(f"cannot write report: {exc}", code=2)

    counts = report.counts
    typer.echo(
        f"wrote {out} - {counts['verified']} verified, {counts['needs_review']} needs review, "
        f"{counts['unsupported']} unsupported"
    )


@app.command()
def verify(
    result: Path = typer.Argument(..., exists=True, readable=True, help="extraction result JSON"),
    document: Path = typer.Argument(
        ..., exists=True, readable=True, help="the PDF it was extracted from"
    ),
    number_style: str | None = typer.Option(
        None,
        "--number-style",
        help='fallback for "60.000" when no number convention is observed: '
        "decimal (sixty) or thousands (sixty thousand); conflicting conventions need review",
    ),
    date_order: str | None = typer.Option(
        None,
        "--date-order",
        help='fallback for "03/04/2026" when no date convention is observed: '
        "dmy or mdy; conflicting conventions need review",
    ),
    ocr_missing_pages: bool = typer.Option(
        False,
        "--ocr-missing-pages",
        help="OCR pages without native words; preserve native pages (requires local OCR)",
    ),
    ocr_all_pages: bool = typer.Option(
        False,
        "--ocr-all-pages",
        help="OCR every rendered page and replace native text (requires local OCR)",
    ),
    out: Path | None = typer.Option(
        None, "--out", help="write the re-verified result here (default: overwrite RESULT)"
    ),
) -> None:
    """Re-ground and re-verify an extraction JSON against DOCUMENT.

    Useful for extractions produced by other tools: RESULT just needs a
    `schema` name (one of fieldproof's built-ins) and a `data` object shaped
    like that schema, with `{value, evidence, page}` at every leaf.
    """
    _check_conventions(number_style, date_order)
    destination = out or result
    try:
        check_report_destination(destination, (document,))
    except OSError as exc:
        _fail(f"cannot write report: {exc}", code=2)
    try:
        raw = read_extraction_json(result.read_bytes(), result.name)
        schema_name = raw.get("schema", "")
        schema_cls = resolve_schema(schema_name)
        if schema_cls is None:
            _fail(
                f'{result.name}\'s "schema" is {schema_name!r}; must name one of '
                f"{sorted(BUILTIN_SCHEMAS)} (by registry key or class name) "
                "to re-verify from the CLI",
                code=2,
            )
        extraction = ExtractionResult.from_dict(raw, schema_cls, source=result.name)
    except ExtractionError as exc:
        _fail(str(exc), code=2)
    doc = _load_document(document, ocr_missing_pages=ocr_missing_pages, ocr_all_pages=ocr_all_pages)
    report = run_verify(
        extraction.data,
        doc,
        default_number_style=number_style,  # type: ignore[arg-type]
        default_date_order=date_order,  # type: ignore[arg-type]
    )

    try:
        write_report(
            destination,
            json.dumps({**extraction.to_dict(), "report": report.to_dict()}, indent=2),
            (document,),
        )
    except OSError as exc:
        _fail(f"cannot write report: {exc}", code=2)

    counts = report.counts
    typer.echo(
        f"wrote {destination} - {counts['verified']} verified, "
        f"{counts['needs_review']} needs review, {counts['unsupported']} unsupported"
    )


@app.command()
def serve(
    host: str = typer.Option("127.0.0.1", "--host"),
    port: int = typer.Option(8000, "--port"),
    reload: bool = typer.Option(
        False, "--reload", help="auto-reload on source changes (development)"
    ),
) -> None:
    """Run the review server (API + UI) at http://HOST:PORT."""
    uvicorn.run("fieldproof.server.app:app", host=host, port=port, reload=reload)


def main() -> None:
    app()


if __name__ == "__main__":
    main()
