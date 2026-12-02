import asyncio

from baseten_bench.smoke import run


def test_smoke_end_to_end(tmp_path):
    report = asyncio.run(run(tmp_path, n=4))
    assert "| requests |" in report.read_text()
