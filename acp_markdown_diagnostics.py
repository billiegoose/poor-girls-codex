"""Diagnostic-only Markdown comparison and reproducible converter regression cases.

No browser/API access is performed here. Each mismatch captures the original
Markdown, bytes actually sent to ACP, final DOM HTML, and reconstructed Markdown.
Cases live outside the default test discovery path until deliberately triaged.
"""
from __future__ import annotations

import difflib
import gzip
import hashlib
import json
import os
import re
from pathlib import Path

from acp_markdown import html_to_markdown


def normalize_markdown(value: str) -> str:
    """Ignore cosmetic whitespace without erasing Markdown structure.

    Paragraph wrapping and blank lines are cosmetic for this diagnostic;
    fenced-code contents, table rows, list structure, and headings are not.
    """
    # A literal fenced response may be wrapped in a presentation escape.
    # The renderer removes the wrapper; it is not part of the delivered code.
    literal = re.fullmatch(r'<escape>((?:`{3,}|~{3,})[^\n]*\n[\s\S]*\n(?:`{3,}|~{3,}))</escape>', value.strip())
    if literal:
        value = literal.group(1)
    lines = value.replace('\r\n', '\n').replace('\r', '\n').split('\n')
    output: list[str] = []
    code_fence: tuple[str, int] | None = None
    for line in lines:
        trimmed = line.strip()
        fence = re.match(r'^\s*(`{3,}|~{3,})', line)
        if code_fence is not None:
            output.append('CODE:' + line)
            if (fence is not None and fence.group(1)[0] == code_fence[0]
                and len(fence.group(1)) >= code_fence[1]
                and re.fullmatch(r'[ `~\t]*', line)):
                code_fence = None
            continue
        if not trimmed:
            continue
        if fence is not None:
            code_fence = (fence.group(1)[0], len(fence.group(1)))
            output.append('CODE:' + trimmed)
            continue
        clean = re.sub(r'[ \t]+', ' ', trimmed)
        if trimmed.startswith('|') and trimmed.endswith('|'):
            output.append('TABLE:' + clean)
        elif re.match(r'^(?:#{1,6}\s|>\s?|[-*+]\s|\d+[.)]\s|[-*_]{3,}\s*$)', trimmed):
            # Indentation matters for nested lists and quoted blocks.
            indentation = len(line) - len(line.lstrip(' '))
            output.append(f'BLOCK:{indentation}:' + clean)
        elif line.endswith('  '):
            output.append('HARD_BREAK:' + clean)
        elif output and output[-1].startswith('PROSE:'):
            output[-1] += ' ' + clean
        else:
            output.append('PROSE:' + clean)
    return '\n'.join(output)


def difference_percent(original: str, streamed: str) -> float:
    a, b = normalize_markdown(original), normalize_markdown(streamed)
    if not a and not b:
        return 0.0
    return round(100 * (1 - difflib.SequenceMatcher(None, a, b, autojunk=False).ratio()), 1)


def save_markdown_regression(original_md: str, streamed_md: str, final_html: str,
                             *, base_dir: Path | None = None) -> Path:
    """Write a separately runnable converter test and compressed diagnostic fixture.

    The case is intentionally excluded from normal discovery so a known failing
    example does not make unrelated PGC tests fail. It can be run directly via
    `python -m unittest discover -s tests/markdown_regressions -p 'test_*.py'`.
    """
    directory = (base_dir or Path(__file__).resolve().parent / 'tests' / 'markdown_regressions')
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    directory.chmod(0o700)
    digest = hashlib.sha256((original_md + '\x00' + final_html).encode('utf-8')).hexdigest()[:16]
    name = f'acp_markdown_{digest}'
    fixture = directory / f'{name}.json.gz'
    test_file = directory / f'test_{name}.py'
    data = {
        'original_md': original_md,
        'streamed_md': streamed_md,
        'final_html': final_html,
        'reconstructed_markdown': html_to_markdown(final_html),
        'difference_percent': difference_percent(original_md, streamed_md),
    }
    if not fixture.exists():
        temporary = directory / f'.{name}.{os.getpid()}.tmp'
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, 'wb') as binary:
                with gzip.open(binary, 'wt', encoding='utf-8') as handle:
                    json.dump(data, handle, ensure_ascii=False)
            os.replace(temporary, fixture)
        finally:
            temporary.unlink(missing_ok=True)
    if not test_file.exists():
        test_file.write_text('''"""Auto-captured ACP Markdown conversion reproduction; may fail until fixed."""
import gzip
import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from acp_markdown import html_to_markdown
from acp_markdown_diagnostics import normalize_markdown


class MarkdownReconstructionRegression(unittest.TestCase):
    def test_html_to_markdown_matches_original(self):
        fixture = Path(__file__).with_name(Path(__file__).stem.removeprefix('test_') + '.json.gz')
        with gzip.open(fixture, 'rt', encoding='utf-8') as handle:
            case = json.load(handle)
        self.assertEqual(
            normalize_markdown(html_to_markdown(case['final_html'])),
            normalize_markdown(case['original_md']),
            'Reconstructed Markdown differs. The fixture also records the ACP-streamed Markdown.',
        )
''', encoding='utf-8')
    return test_file
