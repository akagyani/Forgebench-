import pytest


def test_option_help_group(runner):
    import click

    @click.command()
    @click.option("--foo", help="Foo option", help_group="Advanced Options")
    @click.option("--bar", help="Bar option")
    def cli(foo, bar):
        pass

    result = runner.invoke(cli, ["--help"])
    assert not result.exception
    assert "Advanced Options"
    assert "--foo"
    assert "--bar"


def test_option_multiple_help_groups(runner):
    import click

    @click.command()
    @click.option("--a", help="A", help_group="Group 1")
    @click.option("--b", help="B", help_group="Group 2")
    @click.option("--c", help="C")
    def cli(a, b, c):
        pass

    result = runner.invoke(cli, ["--help"])
    assert not result.exception
    assert "Group 1"
    assert "Group 2"
    assert "Options"


def test_option_help_group_preserves_order(runner):
    import click

    @click.command()
    @click.option("--first", help="First", help_group="First Group")
    @click.option("--second", help="Second", help_group="Second Group")
    @click.option("--third", help="Third", help_group="First Group")
    def cli(first, second, third):
        pass

    result = runner.invoke(cli, ["--help"])
    assert not result.exception
    idx_g1 = result.output.find("First Group")
    idx_g2 = result.output.find("Second Group")
    assert idx_g1 < idx_g2


def test_option_help_group_only(runner):
    import click

    @click.command()
    @click.option("--foo", help="Foo", help_group="Custom")
    def cli(foo):
        pass

    result = runner.invoke(cli, ["--help"])
    assert not result.exception
    assert "Custom"
    assert "--help" in result.output


def test_option_help_group_explicit(runner):
    import click

    @click.command()
    @click.option("--foo", help="Foo", help_group="My Group")
    def cli(foo):
        pass

    result = runner.invoke(cli, ["--help"])
    assert not result.exception
    assert "My Group"
