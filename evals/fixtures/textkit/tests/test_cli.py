from textkit.cli import main


def test_cli_snake(capsys):
    assert main(["snake", "Hello World"]) == 0
    assert capsys.readouterr().out.strip() == "hello_world"
