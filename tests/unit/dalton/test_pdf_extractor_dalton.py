"""Dalton-specific tests for PdfExtractor.extract_bytes and failed/timeout notices."""

from __future__ import annotations

from unittest.mock import create_autospec, patch

import pytest

from src.tools.web.inhouse.backend import CrawlOutput
from src.tools.web.inhouse.extractors.pdf import (
    PdfExtractor,
    PdfParseTimeout,
    _PDF_PARSE_TIMEOUT_MESSAGE,
)
from src.utils.document_text import child as document_child
from src.utils.document_text import read_document


@pytest.mark.asyncio
async def test_extract_bytes_returns_extracted_text() -> None:
    fake_reader = create_autospec(
        read_document,
        return_value=(document_child.OK, "Extracted PDF body", False),
    )
    with patch("src.tools.web.inhouse.extractors.pdf.read_document", new=fake_reader):
        out = await PdfExtractor().extract_bytes(
            b"%PDF-1.4 sample", url="https://example.com/report.pdf"
        )
    assert isinstance(out, CrawlOutput)
    assert out.title == "report"
    assert out.markdown == "Extracted PDF body"
    assert out.parse_timeout is None
    fake_reader.assert_awaited_once()
    assert fake_reader.await_args.args == ("pdf", b"%PDF-1.4 sample")


@pytest.mark.asyncio
async def test_failed_or_timed_out_pdf_read_raises_and_reports_notice() -> None:
    fake_reader = create_autospec(
        read_document,
        return_value=(document_child.FAILED, None, False),
    )
    with patch("src.tools.web.inhouse.extractors.pdf.read_document", new=fake_reader):
        with pytest.raises(PdfParseTimeout):
            await PdfExtractor()._extract_text(b"%PDF-pathological")

        out = await PdfExtractor().extract_bytes(
            b"%PDF-pathological", url="https://example.com/huge.pdf"
        )
    assert isinstance(out, CrawlOutput)
    assert out.markdown == _PDF_PARSE_TIMEOUT_MESSAGE
    assert out.parse_timeout is True
    assert "扫描件" not in out.markdown
