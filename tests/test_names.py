from conftest import default_tags

from logix_tag_mcp.names import resolve, split_base, suggest

TAGS = default_tags()


def test_split_base() -> None:
    assert split_base("Foo") == ("Foo", "")
    assert split_base("Foo.Bar[2].Baz") == ("Foo", ".Bar[2].Baz")
    assert split_base("Foo{5}") == ("Foo", "{5}")
    assert split_base("Foo[1]{5}") == ("Foo", "[1]{5}")
    assert split_base("Local:1:I.Pt00.Data") == ("Local:1:I", ".Pt00.Data")
    assert split_base("Program:MainProgram.Timer1.DN") == (
        "Program:MainProgram.Timer1",
        ".DN",
    )
    assert split_base("Program:MainProgram.Parts[3]") == (
        "Program:MainProgram.Parts",
        "[3]",
    )


def test_bare_with_program() -> None:
    assert resolve("Timer1", "MainProgram", TAGS) == "Program:MainProgram.Timer1"
    assert resolve("Timer1.DN", "MainProgram", TAGS) == "Program:MainProgram.Timer1.DN"


def test_program_case_insensitive_uses_real_case() -> None:
    assert resolve("timer1.dn", "mainprogram", TAGS) == "Program:MainProgram.Timer1.dn"


def test_program_shadows_controller() -> None:
    assert resolve("Shared", "MainProgram", TAGS) == "Program:MainProgram.Shared"
    assert resolve("Shared", None, TAGS) == "Shared"


def test_controller_fallback() -> None:
    assert resolve("Motor1_Run", "MainProgram", TAGS) == "Motor1_Run"
    assert resolve("Motor1_Run", None, TAGS) == "Motor1_Run"


def test_qualified_passthrough() -> None:
    assert resolve("Program:Other.Step", "MainProgram", TAGS) == "Program:Other.Step"
    assert (
        resolve("Program:MainProgram.Timer1.DN", None, TAGS)
        == "Program:MainProgram.Timer1.DN"
    )


def test_module_names_with_colons() -> None:
    assert resolve("Local:1:I.Pt00.Data", None, TAGS) == "Local:1:I.Pt00.Data"
    assert resolve("local:1:i.Pt00.Data", "MainProgram", TAGS) == "Local:1:I.Pt00.Data"


def test_suffixes() -> None:
    assert resolve("Parts[3]", None, TAGS) == "Parts[3]"
    assert resolve("parts{5}", None, TAGS) == "Parts{5}"
    assert resolve("Parts[2]{4}", "Other", TAGS) == "Parts[2]{4}"


def test_unknown_unchanged() -> None:
    assert resolve("Nope.X", "MainProgram", TAGS) == "Nope.X"
    assert resolve("Step", "MainProgram", TAGS) == "Step"


def test_suggest() -> None:
    assert "Motor1_Run" in suggest("Motor1_Rn", TAGS)
    assert "Program:MainProgram.Timer1" in suggest("Timr1", TAGS)
    assert suggest("zzzzzzzz", TAGS) == []
