"""The template fingerprint follows what the schema build imports, not a hand-picked list of directories."""

from pathlib import Path

from looper.db import connection
from tests import schema_template


def _tree(root: Path) -> Path:
    files = {
        "looper/__init__.py": "",
        "looper/db/__init__.py": "from . import migrations\n",
        "looper/db/migrations.py": "from looper.agents.limits import MAX\n\ndef apply():\n    from looper.shared import helper\n",
        "looper/db/schema.sql": "CREATE TABLE a (id INT);\n",
        "looper/agents/__init__.py": "",
        "looper/agents/limits.py": "from .deeper import DEPTH\nMAX = 10\n",
        "looper/agents/deeper.py": "DEPTH = 1\n",
        "looper/shared/__init__.py": "",
        "looper/shared/helper.py": "VALUE = 1\n",
        "looper/agents/unrelated.py": "OTHER = 1\n",
    }
    for name, text in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    return root


def _digest(root: Path) -> str:
    return schema_template.source_digest(root, root / "looper/db")


def test_a_change_in_a_module_the_migrations_import_changes_the_digest(tmp_path):
    root = _tree(tmp_path)
    before = _digest(root)
    for name in ("looper/agents/limits.py", "looper/agents/deeper.py", "looper/shared/helper.py",
                 "looper/db/schema.sql", "looper/db/migrations.py"):  # direct, relative, function-level, own files
        path = root / name
        original = path.read_text()
        path.write_text(original + "\n# changed\n")
        assert _digest(root) != before, name
        path.write_text(original)
        assert _digest(root) == before, name


def test_a_change_in_an_unrelated_module_does_not(tmp_path):
    root = _tree(tmp_path)
    before = _digest(root)
    (root / "looper/agents/unrelated.py").write_text("OTHER = 2\n")
    assert _digest(root) == before


def test_the_real_closure_reaches_the_constant_the_model_name_migration_bakes_into_a_check():
    start = Path(connection.__file__).resolve().parent
    root = start.parent.parent
    closure = {p.relative_to(root).as_posix() for p in schema_template.source_closure(root, start)}
    assert "looper/agents/model_names.py" in closure
    assert "looper/db/migrations/model_name_parameters.py" in closure
    assert all(p.startswith("looper/") for p in closure)
