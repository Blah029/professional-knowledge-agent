"""Configuration validation tests (M1 spec §11)."""
from conftest import make_config, run_cli


def test_unknown_top_level_key_rejected(tmp_path):
    make_config(tmp_path)
    (tmp_path / "config.yaml").write_text(
        (tmp_path / "config.yaml").read_text() + "\nextra_section:\n  foo: 1\n"
    )
    assert run_cli(tmp_path, "process") == 1


def test_unknown_nested_key_rejected(tmp_path):
    make_config(tmp_path)
    text = (tmp_path / "config.yaml").read_text().replace(
        "processing:\n", "processing:\n  bogus_key: 1\n"
    )
    (tmp_path / "config.yaml").write_text(text)
    assert run_cli(tmp_path, "process") == 1


def test_missing_required_key_rejected(tmp_path):
    make_config(tmp_path)
    text = (tmp_path / "config.yaml").read_text().replace(
        "  stable_file_seconds: 0.2\n", ""
    )
    (tmp_path / "config.yaml").write_text(text)
    assert run_cli(tmp_path, "process") == 1


def test_wrong_type_rejected(tmp_path):
    make_config(tmp_path, **{"stable_file_seconds": "never"})
    assert run_cli(tmp_path, "process") == 1


def test_path_escape_rejected(tmp_path):
    make_config(tmp_path)
    text = (tmp_path / "config.yaml").read_text().replace(
        "  inbox: inbox/incoming\n", "  inbox: ../outside\n"
    )
    (tmp_path / "config.yaml").write_text(text)
    assert run_cli(tmp_path, "process") == 1


def test_valid_config_passes(tmp_path):
    make_config(tmp_path)
    assert run_cli(tmp_path, "status") == 0
