import pytest

from conformance.compare import assert_search_injected, file_evidence, same_files


def _write(path, document):
    path.mkdir()
    (path / "run.json").write_bytes(document)
    return path


def test_v3_comparison_ignores_only_sdk_provenance(tmp_path):
    prefix = b'{"apiVersion":"perturb.dev/v3alpha1","value":"before'
    prefix += b',\\"manifest\\":still evidence"'
    host = b'"host":"value }\\" ,\\"manifest\\": here"'
    python = _write(
        tmp_path / "python",
        prefix + b',"manifest":{' + host + b',"perturb.sdk":"python"}}',
    )
    dotnet = _write(
        tmp_path / "dotnet",
        prefix + b',"manifest":{' + host + b',"perturb.sdk":"dotnet"}}',
    )
    same_files(python, dotnet, names=("run.json",))

    (dotnet / "run.json").write_bytes(
        prefix + b',"manifest":{"host":"different","perturb.sdk":"dotnet"}}'
    )
    with pytest.raises(AssertionError):
        same_files(python, dotnet, names=("run.json",))


def test_v3_comparison_detects_host_manifest_difference(tmp_path):
    prefix = b'{"apiVersion":"perturb.dev/v3alpha1","manifest":'
    python = _write(tmp_path / "python", prefix + b'{"host":"one"}}')
    dotnet = _write(tmp_path / "dotnet", prefix + b'{"host":"two"}}')
    with pytest.raises(AssertionError):
        same_files(python, dotnet, names=("run.json",))


def test_embedded_v3_comparison_preserves_host_manifest_and_evidence():
    prefix = (
        b'<script>{"after":{"apiVersion":"perturb.dev/v3alpha1","name":"n","results":[]'
    )
    suffix = (
        b',"manifest":{"host":"} ,\\"manifest\\":","perturb.sdk":"python"}}}</script>'
    )
    python = prefix + suffix
    other = python.replace(b'"python"', b'"dotnet"')
    assert file_evidence(python, "report.html") == file_evidence(other, "report.html")
    assert file_evidence(python, "report.html") != file_evidence(
        other.replace(b'"name":"n"', b'"name":"other"'), "report.html"
    )
    assert file_evidence(python, "report.html") != file_evidence(
        other.replace(b'"host":"}', b'"host":"other'), "report.html"
    )


def test_v3_finding_bytes_have_no_manifest():
    value = b'{"apiVersion":"perturb.dev/v3alpha1","name":"finding"}'
    assert file_evidence(value, "finding-1.json") == value


def test_search_must_show_an_applied_injection():
    search = {
        "candidates": [
            {
                "evidence": [
                    {"events": [{"kind": "inject", "rule": 1, "exposure": "applied"}]}
                ]
            }
        ]
    }
    assert_search_injected(search)
    search["candidates"][0]["evidence"][0]["events"][0]["exposure"] = "ineffective"
    with pytest.raises(AssertionError):
        assert_search_injected(search)
    del search["candidates"][0]["evidence"][0]["events"][0]["exposure"]
    with pytest.raises(AssertionError):
        assert_search_injected(search)


def test_legacy_comparison_retains_existing_behavior(tmp_path):
    prefix = b'{"apiVersion":"perturb.dev/v1","manifest":'
    python = _write(tmp_path / "python", prefix + b'{"host":"one"}}')
    dotnet = _write(tmp_path / "dotnet", prefix + b'{"host":"two"}}')
    same_files(python, dotnet, names=("run.json",))


def test_v1_host_version_label_is_not_a_v3_document(tmp_path):
    document = (
        b'{"apiVersion":"perturb.dev/v1","results":[],"manifest":'
        b'{"apiVersion":"perturb.dev/v3alpha1","other":"host","perturb.sdk":"python"}}'
    )
    other = document.replace(b'"python"', b'"dotnet"')
    python = _write(tmp_path / "python", document)
    dotnet = _write(tmp_path / "dotnet", other)
    same_files(python, dotnet, names=("run.json",))
    assert file_evidence(b"<script>" + document + b"</script>", "report.html") == (
        file_evidence(b"<script>" + other + b"</script>", "report.html")
    )


@pytest.mark.parametrize(
    "changed",
    [
        b'{"apiVersion":"perturb.dev/v3alpha1","value":2,"manifest":{}}',
        b'{"apiVersion":"perturb.dev/v3alpha1","value":1}',
        b'{"apiVersion":"perturb.dev/v3alpha1","manifest":{},"value":1}',
    ],
)
def test_v3_comparison_rejects_changed_or_missing_evidence(tmp_path, changed):
    original = _write(
        tmp_path / "original",
        b'{"apiVersion":"perturb.dev/v3alpha1","value":1,"manifest":{}}',
    )
    other = _write(tmp_path / "other", changed)
    with pytest.raises(AssertionError):
        same_files(original, other, names=("run.json",))
