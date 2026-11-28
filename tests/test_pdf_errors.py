import io
import unittest

from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

from pipeline.ingest import extract


def pdf_with_content_streams(streams):
    writer = PdfWriter()
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
    })
    for data, filter_name in streams:
        page = writer.add_blank_page(300, 300)
        page[NameObject("/Resources")] = DictionaryObject({
            NameObject("/Font"): DictionaryObject({NameObject("/F1"): font})
        })
        stream = DecodedStreamObject()
        stream.set_data(data)
        if filter_name:
            stream[NameObject("/Filter")] = NameObject(filter_name)
        page.replace_contents(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class PdfExtractionErrorTests(unittest.TestCase):
    def test_faulty_page_preserves_surrounding_citations(self):
        for filter_name in ("/ASCIIHexDecode", "/UnknownFilter"):
            with self.subTest(filter_name=filter_name):
                pdf = pdf_with_content_streams([
                    (b"BT /F1 12 Tf (First finding) Tj ET", None),
                    (b"GG>", filter_name),
                    (b"BT /F1 12 Tf (Final finding) Tj ET", None),
                ])
                text, issues = extract(pdf, ".pdf")
                self.assertIn("[p. 1]\nFirst finding", text)
                self.assertIn("[p. 2]\n", text)
                self.assertIn("[p. 3]\nFinal finding", text)
                issue, = issues
                self.assertIn("PDF extraction failed for page 2", issue)

    def test_entirely_unreadable_document_retains_its_obstacle(self):
        pdf = pdf_with_content_streams([(b"GG>", "/UnknownFilter")])
        text, issues = extract(pdf, ".pdf")
        self.assertEqual(text, "")
        issue, = issues
        self.assertIn("PDF extraction failed for page 1", issue)
