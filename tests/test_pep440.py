from gpds.pep440 import parse_version, SimpleSpecifierSet, parse_requirement, canonicalize_name, FallbackVersion

def test_version_comparisons():
    v1 = parse_version("1.9.0")
    v2 = parse_version("1.10.0")
    assert v1 < v2, f"Expected 1.9.0 < 1.10.0, got {v1} vs {v2}"

    v3 = parse_version("2.2.0")
    v4 = parse_version("10.0.0")
    assert v3 < v4, f"Expected 2.2.0 < 10.0.0, got {v3} vs {v4}"

    # pre release
    v_rc = parse_version("2.0.0rc1")
    v_final = parse_version("2.0.0")
    assert v_rc < v_final, f"Expected 2.0.0rc1 < 2.0.0, got {v_rc} vs {v_final}"

def test_specifier_matching():
    spec = SimpleSpecifierSet(">=1.26.4, <2.0.0")
    assert "1.26.4" in spec
    assert "1.26.5" in spec
    assert "2.0.0" not in spec
    assert "2.2.0" not in spec
    assert "1.25.0" not in spec

    spec_tilde = SimpleSpecifierSet("~=1.26.0")
    assert "1.26.4" in spec_tilde
    assert "1.27.0" not in spec_tilde
    assert "1.25.9" not in spec_tilde

def test_parse_requirement():
    name, extras, spec, marker = parse_requirement("\ufeffrequests[socks] >= 2.28.0, < 3.0.0; sys_platform == 'win32'")
    assert name == "requests"
    assert extras == ["socks"]
    assert "2.28.1" in spec
    assert "3.0.0" not in spec
    assert marker == "sys_platform == 'win32'"

def test_canonicalize_name():
    assert canonicalize_name("Typing_Extensions") == "typing-extensions"
    assert canonicalize_name("scikit.learn") == "scikit-learn"
    assert canonicalize_name("Numpy") == "numpy"

if __name__ == "__main__":
    test_version_comparisons()
    test_specifier_matching()
    test_parse_requirement()
    test_canonicalize_name()
    print("ALL PEP440 TESTS PASSED")
