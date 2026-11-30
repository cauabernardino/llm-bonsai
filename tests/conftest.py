import pytest


@pytest.fixture(autouse=True)
def lab_home_of_its_own(monkeypatch: pytest.MonkeyPatch, tmp_path_factory: pytest.TempPathFactory) -> None:
    """No test reads or writes a real lab home: the developer's ~/.config/llm-bonsai may drive a real lab."""
    monkeypatch.setenv("LLM_BONSAI_HOME", str(tmp_path_factory.mktemp("lab-home")))
