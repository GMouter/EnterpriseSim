from enterprisesim.cli import main


def test_cli_end_to_end(db_url, capsys):
    for command in ("init-db", "seed", "seed", "trial-balance", "opening-balance-sheet"):
        assert main(["--database-url", db_url, command]) == 0
    output = capsys.readouterr().out
    assert "52,000,000.00" in output
    assert "32,000,000.00" in output
    assert "20,000,000.00" in output


def test_report_before_seed_fails(db_url, capsys):
    assert main(["--database-url", db_url, "init-db"]) == 0
    assert main(["--database-url", db_url, "trial-balance"]) == 1
    assert "company not found" in capsys.readouterr().err
