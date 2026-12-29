import unittest

from testgraph import select


class PythonDeclarationTests(unittest.TestCase):
    def test_stub_and_exact_marker_are_type_declarations(self):
        paths = ("stubs/foo.pyi", "py.typed", "pkg/py.typed", "pkg/copy.typed")
        assert [select._exemption(path) for path in paths] == [
            "type declaration",
            "type declaration",
            "type declaration",
            None,
        ]
