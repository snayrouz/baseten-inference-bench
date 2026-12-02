import asyncio

from baseten_bench.smoke import run


def test_smoke_end_to_end(tmp_path):
    report = asyncio.run(run(tmp_path, levels=[1, 2]))
    assert "## Cost crossovers" in report.read_text()
