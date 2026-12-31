import pytest

from conformance.compare import same_files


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
