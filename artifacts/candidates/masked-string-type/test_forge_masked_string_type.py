import pytest
import click

def test_masked_string_valid():
    from click.types import MaskedString
    @click.command()
    @click.option("--code", type=MaskedString("AAA-999"))
    def cli(code):
        click.echo(code)

    runner = click.testing.CliRunner()
    result = runner.invoke(cli, ["--code", "ABC-123"])
    assert not result.exception
    assert result.output.strip() == "ABC-123"

def test_masked_string_length_mismatch():
    from click.types import MaskedString
    @click.command()
    @click.option("--code", type=MaskedString("AAA-999"))
    def cli(code):
        click.echo(code)

    runner = click.testing.CliRunner()
    result = runner.invoke(cli, ["--code", "AB-123"])
    assert result.exit_code != 0

def test_masked_string_alpha_failure():
    from click.types import MaskedString
    @click.command()
    @click.option("--code", type=MaskedString("AAA"))
    def cli(code):
        click.echo(code)

    runner = click.testing.CliRunner()
    result = runner.invoke(cli, ["--code", "A1A"])
    assert result.exit_code != 0

def test_masked_string_digit_failure():
    from click.types import MaskedString
    @click.command()
    @click.option("--code", type=MaskedString("999"))
    def cli(code):
        click.echo(code)

    runner = click.testing.CliRunner()
    result = runner.invoke(cli, ["--code", "9A9"])
    assert result.exit_code != 0

def test_masked_string_literal_failure():
    from click.types import MaskedString
    @click.command()
    @click.option("--code", type=MaskedString("A-A"))
    def cli(code):
        click.echo(code)

    runner = click.testing.CliRunner()
    result = runner.invoke(cli, ["--code", "A/A"])
    assert result.exit_code != 0
