from parsecore.models import Block, BlockType
from parsecore.parsers import _merge_cross_page_paragraph_blocks
from parsecore.quality import evaluate_blocks


def test_continuation_content_offsets_survive_hyphen_removal_and_spaces():
    blocks = [
        Block(str(page), "sample", BlockType.PARAGRAPH, text, {"page": page})
        for page, text in enumerate(
            ("The component identi- ", " fier is checked", " during review."), 1
        )
    ]
    (merged,) = _merge_cross_page_paragraph_blocks(blocks)
    parts = merged.metadata["page_segments"]
    assert [merged.content[s["start"] : s["end"]] for s in parts] == [
        "The component identi",
        "fier is checked",
        "during review.",
    ]
    report = evaluate_blocks([merged], source_pdf_page_count=3)
    assert report.page_count == 1
    assert report.content_evidence_page_numbers == (1, 2, 3)
    parts[1]["end"] = len(merged.content) + 1
    report = evaluate_blocks([merged], source_pdf_page_count=3)
    assert report.span_only_page_numbers == (2, 3)
