import pytest


def test_persistent_env_init():
    from click.testing import CliRunner

    runner = CliRunner(persistent_env={"FOO": "bar"})
    assert runner.persistent_env == {"FOO": "bar"}

    default_runner = CliRunner()
    assert default_runner.persistent_env == {}


def test_persistent_env_persists_across_invokes():
    import os
    import click
    from click.testing import CliRunner

    @click.command()
    def cmd():
        click.echo(os.environ.get("MY_KEY", ""))

    runner = CliRunner(persistent_env={"MY_KEY": "persistent_val"})
    res1 = runner.invoke(cmd)
    assert res1.exit_code == 0
    assert res1.output.strip() == "persistent_val"

    res2 = runner.invoke(cmd)
    assert res2.exit_code == 0
    assert res2.output.strip() == "persistent_val"


def test_persistent_env_overridden_by_invoke_env():
    import os
    import click
    from click.testing import CliRunner

    @click.command()
    def cmd():
        click.echo(os.environ.get("MY_KEY", ""))

    runner = CliRunner(persistent_env={"MY_KEY": "initial"})
    res1 = runner.invoke(cmd, env={"MY_KEY": "override"})
    assert res1.exit_code == 0
    assert res1.output.strip() == "override"

    res2 = runner.invoke(cmd)
    assert res2.exit_code == 0
    assert res2.output.strip() == "initial"


def test_persistent_env_override_does_not_mutate_persistent_env():
    import click
    from click.testing import CliRunner

    @click.command()
    def cmd():
        pass

    runner = CliRunner(persistent_env={"VAR": "val1"})
    runner.invoke(cmd, env={"VAR": "val2"})
    assert runner.persistent_env == {"VAR": "val1"}


def test_persistent_env_with_runner_env():
    import os
    import click
    from click.testing import CliRunner

    @click.command()
    def cmd():
        click.echo(f"{os.environ.get('A')}:{os.environ.get('B')}:{os.environ.get('C')}")

    runner = CliRunner(persistent_env={"A": "1", "B": "2"}, env={"B": "runner_b", "C": "3"})
    res = runner.invoke(cmd)
    assert res.exit_code == 0
    assert res.output.strip() == "1:runner_b:3"
