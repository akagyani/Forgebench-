import pytest
import click
from click._utils import UNSET

def test_ephemeral_meta_basic(runner):
    @click.group()
    @click.pass_context
    def cli(ctx):
        ctx.set_meta("ephem_key", "ephem_val", ephemeral=True)
        ctx.set_meta("normal_key", "normal_val", ephemeral=False)

    @cli.command()
    @click.pass_context
    def sub(ctx):
        with pytest.raises(KeyError):
            ctx.get_meta("ephem_key")
        assert ctx.get_meta("normal_key") == "normal_val"

    result = runner.invoke(cli, ["sub"])
    assert not result.exception

def test_ephemeral_meta_retrieval(runner):
    @click.command()
    @click.pass_context
    def cli(ctx):
        ctx.set_meta("test", "value", ephemeral=True)
        assert ctx.get_meta("test") == "value"

    result = runner.invoke(cli, [])
    assert not result.exception

def test_ephemeral_meta_overwrite(runner):
    @click.group()
    @click.pass_context
    def cli(ctx):
        ctx.set_meta("key", "val1", ephemeral=True)
        ctx.set_meta("key", "val2", ephemeral=False)

    @cli.command()
    @click.pass_context
    def sub(ctx):
        assert ctx.get_meta("key") == "val2"

    result = runner.invoke(cli, ["sub"])
    assert not result.exception

def test_ephemeral_meta_dict_assignment(runner):
    @click.group()
    @click.pass_context
    def cli(ctx):
        ctx.meta["dict_key"] = "dict_val"

    @cli.command()
    @click.pass_context
    def sub(ctx):
        assert ctx.get_meta("dict_key") == "dict_val"

    result = runner.invoke(cli, ["sub"])
    assert not result.exception

def test_ephemeral_meta_missing_key(runner):
    @click.command()
    @click.pass_context
    def cli(ctx):
        assert ctx.get_meta("missing", "default_val") == "default_val"
        with pytest.raises(KeyError):
            ctx.get_meta("missing")

    result = runner.invoke(cli, [])
    assert not result.exception
