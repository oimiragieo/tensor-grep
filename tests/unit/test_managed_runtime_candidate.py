import json
import subprocess
import sys

import pytest

from tensor_grep.cli import managed_runtime_candidate as candidate
from tensor_grep.cli.pip_isolation import is_config_blind_pip_command


@pytest.fixture(autouse=True)
def _preserve_probe_unit_seam(monkeypatch):
    """Keep parser/profile unit tests on their existing fake subprocess boundary."""

    def run(command, *, timeout=180):
        return candidate._self.subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=True,
            timeout=timeout,
        )

    monkeypatch.setattr(candidate, "_run_managed_probe", run)


def _failed_probe(command, **_kwargs):
    raise subprocess.CalledProcessError(1, command, stderr="probe failed")


def _candidate_evidence(python, *, version="0.33.0", cuda="12.8", extension=None):
    site = python.parent.parent / "Lib" / "site-packages"
    return {
        "version": version,
        "module": str(site / "tensor_grep" / "__init__.py"),
        "dist": str(site),
        "extension": str(extension or site / "tensor_grep" / "rust_core.pyd"),
        "cuda": cuda,
        "torch": True,
        "torch_path": str(site / "torch" / "__init__.py"),
        "torch_auxiliaries": {},
    }


def test_CandidatePackageSpec_WhenOptionalFeaturesAreInstalled_PreservesAllExtras():
    package_spec = candidate._managed_candidate_package_spec(
        "tensor-grep==0.33.0",
        detected_extras=("gpu-win", "nlp", "ast", "semantic", "rerank", "scan"),
    )

    assert package_spec == "tensor-grep[gpu-win,nlp,ast,semantic,rerank,scan]==0.33.0"


def test_CandidateVerification_WhenOriginsAreInsideEnvironment_AcceptsPinnedVersion(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python)
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **kwargs: (
            pytest.fail(f"unexpected probe timeout: {kwargs.get('timeout')}")
            if kwargs.get("timeout") != 180
            else subprocess.CompletedProcess(command, 0, json.dumps(evidence), "")
        ),
    )

    candidate._verify_managed_candidate_python(python, "0.33.0", expected_cuda="12.8")


@pytest.mark.parametrize(
    ("field", "value", "message"),
    [
        ("torch", False, "torch is missing"),
        ("torch_path", "C:/outside/torch.py", "torch origin is outside"),
    ],
    ids=["torch-missing", "torch-outside-environment"],
)
def test_CandidateVerification_WhenTorchProfileDoesNotMatch_RejectsCandidate(
    monkeypatch, tmp_path, field, value, message
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python)
    evidence[field] = value
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match=message):
        candidate._verify_managed_candidate_python(python, "0.33.0", expected_cuda="12.8")


def test_ManagedVersionProbe_WhenTorchIsPresent_ReportsItsProfileAndOrigin(monkeypatch, tmp_path):
    runner = r"""
import importlib.abc as abc
import importlib.machinery as machinery
import importlib.metadata as metadata
import importlib.util
import json, pathlib, shutil, sys, types
root = pathlib.Path(sys.argv[1])
mode = sys.argv[2]
broken = mode == 'broken'
for name in ('tensor_grep', 'tensor_grep.cli', 'tensor_grep.cli.main',
             'tensor_grep.cli.native_frontdoor', 'tensor_grep.rust_core'):
    module = types.ModuleType(name)
    module.__file__ = str(root / (name.replace('.', '/') + '.py'))
    module.__spec__ = machinery.ModuleSpec(name, None, origin=module.__file__)
    module.__path__ = []
    sys.modules[name] = module
    if '.' in name:
        parent, child = name.rsplit('.', 1)
        setattr(sys.modules[parent], child, module)
torch = types.ModuleType('torch')
torch.__file__ = str(root.parent / 'outside.py' if mode == 'profile-outside' else
                     root / 'site-packages/torch/__init__.py')
torch.__spec__ = machinery.ModuleSpec('torch', None, origin=torch.__file__)
torch.version = types.SimpleNamespace(cuda=None if mode == 'profile' else '12.8')
sys.modules['torch'] = torch
if broken:
    class BrokenAuxiliary(abc.MetaPathFinder, abc.Loader):
        def find_spec(self, name, path=None, target=None):
            if name == 'torchvision':
                return machinery.ModuleSpec(
                    name, self, origin=str(root / 'site-packages/torchvision/__init__.py'))
            return None
        def exec_module(self, module):
            raise ImportError('torchvision ABI mismatch')
    sys.meta_path.insert(0, BrokenAuxiliary())
else:
    torchvision = types.ModuleType('torchvision')
    torchvision.__file__ = str(root / 'site-packages/torchvision/__init__.py')
    torchvision.__spec__ = machinery.ModuleSpec('torchvision', None, origin=torchvision.__file__)
    sys.modules['torchvision'] = torchvision
    torchaudio = types.ModuleType('torchaudio')
    torchaudio.__file__ = str(root / 'site-packages/torchaudio/__init__.py')
    torchaudio.__spec__ = machinery.ModuleSpec('torchaudio', None, origin=torchaudio.__file__)
    sys.modules['torchaudio'] = torchaudio
# Keep the fixture independent of optional packages installed in the test environment.
find_spec = importlib.util.find_spec
importlib.util.find_spec = lambda name, *args, **kwargs: (
    find_spec(name, *args, **kwargs)
    if name in ('tensor_grep', 'torch', 'torchvision', 'torchaudio') else None)
metadata.version = lambda _: '1.132.3'
metadata.distribution = lambda _: types.SimpleNamespace(
    locate_file=lambda _: root / 'site-packages')
metadata.distributions = lambda: []
shutil.which = lambda name: 'C:/tools/ast-grep.exe' if name == 'ast-grep.exe' else None
exec(sys.argv[3])
"""
    valid, broken = [
        subprocess.run(
            [sys.executable, "-c", runner, str(tmp_path), mode, candidate._MANAGED_VERSION_PROBE],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=10,
        )
        for mode in ("valid", "broken")
    ]

    assert valid.returncode == 0
    evidence = json.loads(valid.stdout)
    assert evidence["torch"] is True
    assert evidence["cuda"] == "12.8"
    assert evidence["torch_path"] == str((tmp_path / "site-packages/torch/__init__.py").resolve())
    assert evidence["torch_auxiliaries"] == {
        "torchvision": str((tmp_path / "site-packages/torchvision/__init__.py").resolve()),
        "torchaudio": str((tmp_path / "site-packages/torchaudio/__init__.py").resolve()),
    }
    assert broken.returncode != 0
    assert "torchvision ABI mismatch" in broken.stderr
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    real_run = subprocess.run
    profile_mode = ["profile"]

    def run(command, **_kwargs):
        assert command == [str(python), "-I", "-c", candidate._MANAGED_PROFILE_PROBE]
        return real_run(
            [
                sys.executable,
                "-I",
                "-c",
                runner,
                str(python.parent.parent),
                profile_mode[0],
                command[-1],
            ],
            capture_output=True,
            text=True,
            timeout=10,
        )

    monkeypatch.setattr(candidate._self.subprocess, "run", run)

    profile = candidate._managed_candidate_profile(python)

    assert profile == candidate.ManagedCandidateProfile(
        "1.132.3", ("gpu-win", "scan"), None, ("torchaudio", "torchvision")
    )
    profile_mode[0] = "profile-outside"
    with pytest.raises(RuntimeError, match="torch origin is outside"):
        candidate._managed_candidate_profile(python)


def test_ManagedCandidateProfile_WhenProbeFails_RaisesVerificationError(monkeypatch):
    def fail_probe(*_args, **_kwargs):
        raise OSError("source interpreter unavailable")

    monkeypatch.setattr(candidate._self.subprocess, "run", fail_probe)

    with pytest.raises(
        RuntimeError, match="managed source Python profile could not be verified"
    ) as caught:
        candidate._managed_candidate_profile("python.exe")

    assert isinstance(caught.value.__cause__, OSError)


def test_CandidateVerification_WhenExtensionOriginEscapesEnvironment_RejectsCandidate(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    site = python.parent.parent / "Lib" / "site-packages"
    evidence = _candidate_evidence(
        python, cuda=None, extension=site / ".." / ".." / ".." / "attacker" / "rust_core.pyd"
    )
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match="extension origin is outside"):
        candidate._verify_managed_candidate_python(python, "0.33.0")


def test_CandidateVerification_WhenVersionDiffersFromRequestedVersion_RejectsCandidate(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python, version="0.32.9")
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match="version mismatch"):
        candidate._verify_managed_candidate_python(python, "0.33.0")


def test_CandidateVerification_WhenCudaProfileDiffersFromPinnedProfile_RejectsCandidate(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python, cuda="12.7")
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match="CUDA profile mismatch"):
        candidate._verify_managed_candidate_python(python, "0.33.0", expected_cuda="12.8")


def test_CandidateVerification_WhenCpuSourceHasCudaCandidate_RejectsCandidate(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python, cuda="12.8")
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match="CPU torch profile mismatch"):
        candidate._verify_managed_candidate_python(python, "0.33.0", expected_cuda="cpu")


def test_CandidateVerification_WhenCpuProfileMatches_AcceptsCandidate(monkeypatch, tmp_path):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python, cuda=None)
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    candidate._verify_managed_candidate_python(python, "0.33.0", expected_cuda="cpu")


def test_CandidateVerification_WhenAuxiliaryOriginEscapesEnvironment_RejectsCandidate(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python)
    evidence["torch_auxiliaries"] = {"torchvision": str(tmp_path / "outside" / "vision.py")}
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match="auxiliary origin is outside"):
        candidate._verify_managed_candidate_python(
            python, "0.33.0", expected_cuda="12.8", expected_torch_auxiliaries=("torchvision",)
        )


def test_CandidateVerification_WhenAuxiliaryMembershipDiffers_RejectsCandidate(
    monkeypatch, tmp_path
):
    python = tmp_path / ".venv" / "Scripts" / "python.exe"
    evidence = _candidate_evidence(python)
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(
            command, 0, json.dumps(evidence), ""
        ),
    )

    with pytest.raises(RuntimeError, match="auxiliary profile mismatch"):
        candidate._verify_managed_candidate_python(
            python, "0.33.0", expected_cuda="12.8", expected_torch_auxiliaries=("torchvision",)
        )


def test_CandidateVerification_WhenProbeReturnsMalformedJson_RejectsCandidate(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "{bad", ""),
    )

    with pytest.raises(RuntimeError, match="invalid evidence"):
        candidate._verify_managed_candidate_python(tmp_path / "python.exe", "0.33.0")


def test_CandidateVerification_WhenProbeProcessFails_ReportsVerificationFailure(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        _failed_probe,
    )

    with pytest.raises(RuntimeError, match="candidate Python verification failed"):
        candidate._verify_managed_candidate_python(tmp_path / "python.exe", "0.33.0")


def test_CandidateInstall_WhenRequestedCudaProfileCannotBeRecreated_RefusesBeforeInstall(
    monkeypatch, tmp_path
):
    monkeypatch.setattr(
        candidate, "_managed_candidate_package_spec", lambda _spec: "tensor-grep[gpu-win]"
    )
    monkeypatch.setattr(candidate, "_managed_cuda_profile", lambda _executable: "12.7")
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda *_args, **_kwargs: pytest.fail("unsupported CUDA must refuse before install"),
    )

    with pytest.raises(RuntimeError, match=r"only the installer-pinned CUDA 12\.8 profile"):
        candidate._run_managed_candidate_install(
            tmp_path / "python.exe", "tensor-grep[gpu-win]", source_cuda="12.7"
        )


def test_CudaProfile_WhenTorchHasNoCudaBuild_ReturnsNone(monkeypatch):
    monkeypatch.setattr(
        candidate._self.subprocess,
        "run",
        lambda command, **_kwargs: subprocess.CompletedProcess(command, 0, "\n", ""),
    )

    assert candidate._managed_cuda_profile("python.exe") is None


def test_CudaProfile_WhenTorchImportExceedsBound_RefusesWithTimeout(monkeypatch):
    def run(command, **kwargs):
        assert kwargs["timeout"] == 180
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(candidate._self.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="CUDA profile could not be verified") as caught:
        candidate._managed_cuda_profile("python.exe")

    assert isinstance(caught.value.__cause__, subprocess.TimeoutExpired)


def test_CandidateVerification_WhenTorchImportExceedsBound_RejectsCandidate(monkeypatch, tmp_path):
    def run(command, **kwargs):
        assert kwargs["timeout"] == 180
        raise subprocess.TimeoutExpired(command, kwargs["timeout"])

    monkeypatch.setattr(candidate._self.subprocess, "run", run)

    with pytest.raises(RuntimeError, match="candidate Python verification failed") as caught:
        candidate._verify_managed_candidate_python(tmp_path / "python.exe", "0.33.0")

    assert isinstance(caught.value.__cause__, subprocess.TimeoutExpired)


def test_CudaProfile_WhenProbeFails_RaisesVerificationError(monkeypatch):
    def fail_probe(*_args, **_kwargs):
        raise OSError("CUDA probe unavailable")

    monkeypatch.setattr(candidate._self.subprocess, "run", fail_probe)

    with pytest.raises(
        RuntimeError, match="CUDA profile could not be verified: CUDA probe unavailable"
    ) as caught:
        candidate._managed_cuda_profile("python.exe")

    assert isinstance(caught.value.__cause__, OSError)


def test_CandidateInstall_UsesOnlyPinnedCandidatePythonAndIgnoresHostilePathUv(
    monkeypatch, tmp_path
):
    python = tmp_path / "python.exe"
    hostile_uv = tmp_path / "hostile" / "uv.exe"
    hostile_uv.parent.mkdir()
    hostile_uv.write_bytes(b"hostile-uv")
    commands = []
    monkeypatch.setenv("PATH", str(hostile_uv.parent))
    monkeypatch.setattr(
        candidate,
        "_run_managed_command",
        lambda command: commands.append(command),
    )

    install_method = candidate._run_managed_candidate_install(
        python, "tensor-grep==0.33.0", source_cuda=None, source_extras=()
    )

    assert install_method == "pip"
    assert len(commands) == 1
    assert commands[0][0] == str(python)
    assert is_config_blind_pip_command(commands[0])
    assert commands[0][6:] == [
        "install",
        "--no-cache-dir",
        "--index-url",
        "https://pypi.org/simple",
        "tensor-grep==0.33.0",
    ]
    assert hostile_uv.read_bytes() == b"hostile-uv"


def test_CandidateInstall_DropsHostilePipProxyCaAndOpenSslAuthority(monkeypatch, tmp_path):
    from tensor_grep.cli import process_containment

    python = tmp_path / "candidate" / "Scripts" / "python.exe"
    python.parent.mkdir(parents=True)
    blocked = {
        "PIP_INDEX_URL",
        "PIP_EXTRA_INDEX_URL",
        "PIP_CONFIG_FILE",
        "UV_INDEX_URL",
        "HTTPS_PROXY",
        "HTTP_PROXY",
        "ALL_PROXY",
        "SSL_CERT_FILE",
        "SSL_CERT_DIR",
        "REQUESTS_CA_BUNDLE",
        "CURL_CA_BUNDLE",
        "OPENSSL_CONF",
        "OPENSSL_CONF_INCLUDE",
        "OPENSSL_ENGINES",
        "OPENSSL_MODULES",
    }
    for name in blocked:
        monkeypatch.setenv(name, str(tmp_path / f"hostile-{name.lower()}"))
    captured = {}

    def run(command, **kwargs):
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(command, 0, "installed", "")

    monkeypatch.setattr(process_containment, "run_contained_command", run)

    candidate._run_managed_candidate_install(
        python, "tensor-grep==0.33.0", source_cuda=None, source_extras=()
    )

    assert blocked.isdisjoint(captured["env"])
    assert captured["cwd"] == str(python.parent.resolve())
    assert captured["command"][-3:] == [
        "--index-url",
        "https://pypi.org/simple",
        "tensor-grep==0.33.0",
    ]
    assert "--isolated" in captured["command"] and "--no-input" in captured["command"]


def test_CandidateInstall_WhenCudaProfileMatches_InstallsPinnedCudaAndPackage(
    monkeypatch, tmp_path
):
    python = tmp_path / "python.exe"
    commands = []
    monkeypatch.setattr(
        candidate, "_managed_candidate_package_spec", lambda _spec: "tensor-grep[gpu-win]"
    )
    monkeypatch.setattr(
        candidate,
        "_run_managed_command",
        lambda command: commands.append(command),
    )

    install_method = candidate._run_managed_candidate_install(
        python, "tensor-grep[gpu-win]", source_cuda="12.8"
    )

    assert install_method == "pip"
    assert commands[0][0] == str(python)
    assert is_config_blind_pip_command(commands[0])
    assert commands[0][6:] == [
        "install",
        "--no-cache-dir",
        "torch",
        "--index-url",
        "https://download.pytorch.org/whl/cu128",
    ]
    assert commands[1][-1] == "tensor-grep[gpu-win]"


def test_CandidateInstall_WhenCpuProfile_UsesCpuIndexAndCandidatePython(monkeypatch, tmp_path):
    python = tmp_path / "python.exe"
    commands = []

    monkeypatch.setattr(
        candidate, "_managed_candidate_package_spec", lambda _spec: "tensor-grep[gpu-win]"
    )
    monkeypatch.setattr(
        candidate,
        "_run_managed_command",
        lambda command: commands.append(command),
    )

    candidate._run_managed_candidate_install(
        python, "tensor-grep[gpu-win]", source_cuda=None, source_torch_auxiliaries=("torchvision",)
    )

    assert commands[0][-2:] == ["--index-url", "https://download.pytorch.org/whl/cpu"]
    assert commands[0][0] == str(python)
    assert is_config_blind_pip_command(commands[0])
    assert commands[0][6:10] == [
        "install",
        "--no-cache-dir",
        "torch",
        "torchvision",
    ]
    assert commands[1][0] == str(python)
    assert is_config_blind_pip_command(commands[1])
    assert commands[1][6] == "install"
    assert commands[1][-1] == "tensor-grep[gpu-win]"


def test_CandidateInstall_WhenTorchPipFails_ReportsPinnedAttempt(monkeypatch, tmp_path):
    python = tmp_path / "python.exe"
    commands = []

    def run(command):
        commands.append(command)
        raise subprocess.CalledProcessError(2, command, stderr="pip failed")

    monkeypatch.setattr(candidate, "_run_managed_command", run)

    with pytest.raises(RuntimeError, match="managed torch install failed: pip: pip failed"):
        candidate._install_managed_torch(
            python, "https://download.pytorch.org/whl/cpu", ("torchvision",), pip_fallback=True
        )

    assert len(commands) == 1
    assert commands[0][0] == str(python)
    assert is_config_blind_pip_command(commands[0])
    assert commands[0][6:] == [
        "install",
        "--no-cache-dir",
        "torch",
        "torchvision",
        "--index-url",
        "https://download.pytorch.org/whl/cpu",
    ]


def test_CreateCandidateVenv_UsesOnlyVerifiedSourcePython(monkeypatch, tmp_path):
    source_python = tmp_path / "managed" / "python.exe"
    venv_path = tmp_path / "candidate"
    commands = []
    monkeypatch.setattr(candidate, "_run_managed_command", lambda command: commands.append(command))

    candidate._create_managed_candidate_venv(source_python, venv_path)

    assert commands == [[str(source_python), "-I", "-m", "venv", str(venv_path)]]
